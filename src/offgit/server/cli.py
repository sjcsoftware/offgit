"""``offgit-server``: RPC entry point (forced SSH command) and admin commands.

Admin commands are run by an administrator on the server, as the service user:
``sudo -u offgit /opt/offgit/venv/bin/offgit-server <command>``.  They are never
reachable through the restricted RPC key.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Annotated, Any

import typer

from offgit import __version__

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    rich_markup_mode=None,
    pretty_exceptions_enable=False,
    context_settings={"help_option_names": ["-h", "--help"]},
    help="offgit server: SSH-launched RPC and administration of the authoritative store.",
)

JsonOpt = Annotated[bool, typer.Option("--json", help="Machine-readable output.")]
ConfigOpt = Annotated[
    str | None, typer.Option("--config", help="Server config (default /etc/offgit/server.toml).")
]


def _version_cb(value: bool) -> None:
    if value:
        typer.echo(f"offgit-server {__version__}")
        raise typer.Exit(0)


@app.callback()
def _main(
    version: Annotated[
        bool, typer.Option("--version", callback=_version_cb, is_eager=True, help="Show version.")
    ] = False,
) -> None:
    os.umask(0o077)


def _settings(config: str | None):  # type: ignore[no-untyped-def]
    from offgit.server.settings import SettingsError, load_settings

    try:
        return load_settings(config)
    except SettingsError as exc:
        _fail(f"configuration error: {exc}", 2)


def _fail(msg: str, code: int = 1) -> None:
    typer.echo(f"offgit-server: error: {msg}", err=True)
    raise typer.Exit(code)


def _emit(data: Any, json_out: bool, human: str) -> None:
    if json_out:
        typer.echo(json.dumps(data, indent=2, sort_keys=True))
    else:
        typer.echo(human)


@app.command()
def rpc() -> None:
    """Serve one RPC request on stdin/stdout (used as the SSH forced command)."""
    from offgit.server.rpc import serve

    raise typer.Exit(serve())


@app.command("init-store")
def init_store(config: ConfigOpt = None, json_out: JsonOpt = False) -> None:
    """Create the empty authoritative store (refuses to overwrite)."""
    from offgit.server.schema import StoreError
    from offgit.server.schema import init_store as _init

    s = _settings(config)
    s.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    s.locks_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        server_id, epoch = _init(s.store_path)
    except StoreError as exc:
        _fail(exc.message, 2)
    _emit(
        {"store": str(s.store_path), "server_id": server_id, "server_epoch": epoch},
        json_out,
        f"Created {s.store_path}\nserver id {server_id}\nepoch     {epoch}",
    )


@app.command()
def verify(config: ConfigOpt = None, json_out: JsonOpt = False) -> None:
    """Full consistency check of the live store (integrity, FKs, blobs, manifests)."""
    from offgit.server.locks import flock
    from offgit.server.schema import StoreError, connect, verify_connection

    s = _settings(config)
    if not s.store_path.exists():
        _fail("store does not exist", 2)
    try:
        with flock(
            s.locks_dir / "maintenance.lock", exclusive=False, timeout=s.lock_timeout_seconds
        ):
            conn = connect(s.store_path, busy_timeout_ms=s.busy_timeout_ms)
            try:
                rep = verify_connection(conn)
            finally:
                conn.close()
    except StoreError as exc:
        _fail(exc.message)
    d = rep.to_dict()
    human = (
        f"{'OK' if rep.ok else 'FAILED'}: {rep.projects} projects, {rep.revisions} revisions, "
        f"{rep.blobs} blobs ({rep.blob_bytes} bytes), schema {rep.schema_version}"
    )
    if rep.problems:
        human += "\n" + "\n".join(f"  - {p}" for p in rep.problems)
    _emit(d, json_out, human)
    raise typer.Exit(0 if rep.ok else 1)


@app.command()
def info(config: ConfigOpt = None, json_out: JsonOpt = False) -> None:
    """Diagnostics: paths, identity, usage, limits, backup health."""
    from offgit.server.health import health_summary, read_health
    from offgit.server.schema import StoreError
    from offgit.server.store import Store

    s = _settings(config)
    data: dict[str, Any] = {
        "version": __version__,
        "config": str(s.config_path) if s.config_path else None,
        "data_dir": str(s.data_dir),
        "store": str(s.store_path),
        "limits": s.limits,
        "backup_repository": s.backup.repository,
    }
    try:
        store = Store(s)
        try:
            data.update({"server_id": store.server_id, "server_epoch": store.server_epoch})
            data["usage"] = store.usage()
        finally:
            store.close()
    except StoreError as exc:
        data["store_error"] = exc.message
    health = read_health(s.health_path)
    data["backup"] = health_summary(s.health_path)
    if health.get("last_error"):
        data["backup"]["last_error"] = health["last_error"]
    if health.get("snapshot_id"):
        data["backup"]["snapshot_id"] = health["snapshot_id"]
    _emit(data, json_out, json.dumps(data, indent=2, sort_keys=True))


@app.command()
def projects(config: ConfigOpt = None, json_out: JsonOpt = False) -> None:
    """List projects in the store."""
    from offgit.server.store import Store

    s = _settings(config)
    store = Store(s)
    try:
        res = store.projects()
    finally:
        store.close()
    lines = [
        f"{p['revision']:>6}  {p['files']:>4} files  {p['bytes']:>9} B  {p['canonical_remote']}  {p['id'][:12]}"
        for p in res["projects"]
    ]
    _emit(res, json_out, "\n".join(lines) or "(no projects)")


@app.command()
def export(
    project: Annotated[str, typer.Option("--project", help="Project id or canonical identity.")],
    destination: Annotated[Path, typer.Option("--destination", help="New, empty directory.")],
    revision: Annotated[int | None, typer.Option("--revision")] = None,
    config: ConfigOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """Export one project revision as manifest.json + files/ for inspection (read-only)."""
    from offgit.server.export import ExportError, export_project
    from offgit.server.store import Store

    s = _settings(config)
    store = Store(s)
    try:
        manifest = export_project(store, project, destination, revision)
    except ExportError as exc:
        _fail(str(exc), 2)
    finally:
        store.close()
    _emit(
        manifest,
        json_out,
        f"Exported {manifest['canonical_remote']} revision {manifest['revision']} to {destination}",
    )


@app.command()
def snapshot(
    destination: Annotated[Path, typer.Option("--destination", help="New, empty directory.")],
    config: ConfigOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """Write a verified consistent snapshot (store.sqlite3 + manifest.json) without uploading."""
    from offgit.server.backup import BackupError, create_snapshot

    s = _settings(config)
    try:
        manifest = create_snapshot(s, destination)
    except BackupError as exc:
        _fail(str(exc))
    _emit(
        manifest,
        json_out,
        f"Snapshot written to {destination} (sha256 {manifest['db_sha256'][:16]}…)",
    )


@app.command("backup-init")
def backup_init(
    adopt_existing: Annotated[
        bool,
        typer.Option("--adopt-existing", help="Record an already-initialized restic repository."),
    ] = False,
    config: ConfigOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """One-time: create the restic password file (if absent) and init/adopt the repository."""
    from offgit.server.backup import BackupError
    from offgit.server.backup import backup_init as _bi
    from offgit.server.locks import LockBusy

    s = _settings(config)
    try:
        res = _bi(s, adopt_existing=adopt_existing)
    except (BackupError, LockBusy) as exc:
        _fail(str(exc))
    human = f"Repository {s.backup.repository} recorded (id {res['repository_id'][:12]}…)"
    if res["created_password_file"]:
        human += (
            f"\nA new restic password was generated in {res['password_file']} (not printed)."
            "\nCopy it to a safe place OFF this server now; without it the backup is unrecoverable."
        )
    _emit(res, json_out, human)


@app.command()
def backup(config: ConfigOpt = None, json_out: JsonOpt = False) -> None:
    """Snapshot, verify and upload an encrypted versioned backup with restic."""
    from offgit.server.backup import BackupError, run_backup

    s = _settings(config)
    try:
        res = run_backup(s)
    except BackupError as exc:
        _fail(str(exc))
    _emit(
        res,
        json_out,
        f"Backup ok: snapshot {res['snapshot_id']} ({res['manifest']['projects']} projects)",
    )


@app.command("backup-status")
def backup_status(config: ConfigOpt = None, json_out: JsonOpt = False) -> None:
    """Show the last backup attempt/success recorded on this server."""
    from offgit.server.health import read_health

    s = _settings(config)
    h = read_health(s.health_path)
    if not h:
        _emit({}, json_out, "No backup has been attempted yet")
        raise typer.Exit(1)
    _emit(h, json_out, json.dumps(h, indent=2, sort_keys=True))
    raise typer.Exit(0 if h.get("last_result") == "ok" else 1)


@app.command("backup-forget")
def backup_forget(
    prune: Annotated[
        bool, typer.Option("--prune", help="Also prune unreferenced data (slow).")
    ] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show what would be removed.")] = False,
    config: ConfigOpt = None,
) -> None:
    """Apply the cloud retention policy (only after a successful backup)."""
    from offgit.server.backup import BackupError, forget
    from offgit.server.locks import LockBusy

    s = _settings(config)
    try:
        out = forget(s, prune=prune, dry_run=dry_run)
    except (BackupError, LockBusy) as exc:
        _fail(str(exc))
    typer.echo(out)


@app.command("backup-check")
def backup_check(
    read_data_subset: Annotated[str | None, typer.Option("--read-data-subset")] = None,
    config: ConfigOpt = None,
) -> None:
    """Run 'restic check' against the backup repository."""
    from offgit.server.backup import BackupError, check
    from offgit.server.locks import LockBusy

    s = _settings(config)
    try:
        out = check(s, read_data_subset=read_data_subset)
    except (BackupError, LockBusy) as exc:
        _fail(str(exc))
    typer.echo(out)


@app.command()
def restore(
    source: Annotated[Path, typer.Option("--from", help="Validated restored backup directory.")],
    yes: Annotated[bool, typer.Option("--yes", help="Confirm replacing the live store.")] = False,
    new_server_id: Annotated[bool, typer.Option("--new-server-id")] = False,
    config: ConfigOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """Validate a backup stage and atomically install it as the live store (new epoch)."""
    from offgit.server.restore import RestoreError, locate_stage, restore_store, validate_stage

    s = _settings(config)
    try:
        stage = locate_stage(source)
        checked = validate_stage(stage)
    except RestoreError as exc:
        _fail(str(exc), 2)
    m = checked["manifest"]
    typer.echo(
        f"Backup stage {stage}\n  captured {m.get('captured_at')}, {m.get('projects')} projects, "
        f"server {m.get('server_id')}",
        err=True,
    )
    if not yes:
        if not sys.stdin.isatty():
            _fail("confirmation required: re-run with --yes", 2)
        if not typer.confirm(
            "Replace the live store with this backup? (a safety copy is kept)", err=True
        ):
            _fail("aborted", 2)
    try:
        res = restore_store(s, stage, new_server_id=new_server_id)
    except RestoreError as exc:
        _fail(str(exc))
    _emit(
        res,
        json_out,
        f"Restored. New server epoch {res['server_epoch']}.\n"
        f"Previous store copy: {res['previous_store_copy']}\n"
        "Every client must now run 'offgit rebaseline' in each worktree.",
    )


@app.command()
def migrate(config: ConfigOpt = None, yes: Annotated[bool, typer.Option("--yes")] = False) -> None:
    """Upgrade the store schema (takes a consistent pre-migration copy first)."""
    from offgit.server.migrate import MigrationError, migrate_store

    s = _settings(config)
    if not yes and not (
        sys.stdin.isatty() and typer.confirm("Migrate the store schema?", err=True)
    ):
        _fail("confirmation required: re-run with --yes", 2)
    try:
        res = migrate_store(s)
    except MigrationError as exc:
        _fail(str(exc))
    typer.echo(res)


def main() -> None:
    app(prog_name="offgit-server")


if __name__ == "__main__":  # pragma: no cover
    main()
