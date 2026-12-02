"""``offgitd``: RPC entry point (forced SSH command), device onboarding and admin commands.

Store administration commands always run as the ``offgit`` service user: when an
administrator runs them from their own account (or as root), ``offgitd``
re-executes itself through ``sudo -u offgit``.  None of this is reachable through
the restricted RPC key, which can only run ``offgitd rpc``.
(The installer keeps an ``offgit-server`` link only where old authorized_keys lines use it.)
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Annotated, Any

import typer

from offgit import __version__
from offgit.sizes import human_bytes

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    rich_markup_mode=None,
    pretty_exceptions_enable=False,
    context_settings={"help_option_names": ["-h", "--help"]},
    help="offgitd: the offgit server. Add devices, run backups, administer the store.",
)

SERVICE_USER = "offgit"
# /etc/offgit is root:offgit 0750: an admin can stat the directory but not files inside it.
SERVER_CONFIG_DIR = Path("/etc/offgit")
# Commands that touch the store/data dir and therefore must run as the service user.
STORE_COMMANDS = frozenset(
    {
        "init-store", "verify", "info", "projects", "export", "snapshot", "backup-init",
        "backup", "backup-status", "backup-forget", "backup-check", "restore", "migrate",
    }
)  # fmt: skip


def _maybe_reexec_as_service_user(command: str | None) -> None:
    """Re-run store commands as the ``offgit`` user on a standard install."""
    if command not in STORE_COMMANDS or os.environ.get("OFFGIT_SERVER_CONFIG"):
        return
    import pwd

    try:
        pw = pwd.getpwnam(SERVICE_USER)
    except KeyError:
        return
    try:
        installed = SERVER_CONFIG_DIR.is_dir()
    except OSError:
        installed = False
    if os.geteuid() == pw.pw_uid or not installed:
        return
    exe = sys.argv[0] if os.path.isabs(sys.argv[0]) else shutil.which(sys.argv[0])
    if not exe:
        return
    os.execvp("sudo", ["sudo", "-u", SERVICE_USER, "-H", "--", exe, *sys.argv[1:]])  # noqa: S606


JsonOpt = Annotated[bool, typer.Option("--json", help="Machine-readable output.")]
ConfigOpt = Annotated[
    str | None, typer.Option("--config", help="Server config (default /etc/offgit/server.toml).")
]


def _version_cb(value: bool) -> None:
    if value:
        typer.echo(f"offgitd {__version__}")
        raise typer.Exit(0)


@app.callback()
def _main(
    ctx: typer.Context,
    version: Annotated[
        bool, typer.Option("--version", callback=_version_cb, is_eager=True, help="Show version.")
    ] = False,
) -> None:
    os.umask(0o077)
    _maybe_reexec_as_service_user(ctx.invoked_subcommand)


def _settings(config: str | None):  # type: ignore[no-untyped-def]
    from offgit.server.settings import SettingsError, load_settings

    try:
        return load_settings(config)
    except SettingsError as exc:
        _fail(f"configuration error: {exc}", 2)


def _fail(msg: str, code: int = 1) -> None:
    typer.echo(f"offgitd: error: {msg}", err=True)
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
    s.blobs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    s.uploads_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        server_id, epoch = _init(s.store_path, s.blobs_dir)
    except StoreError as exc:
        _fail(exc.message, 2)
    _emit(
        {"store": str(s.store_path), "server_id": server_id, "server_epoch": epoch},
        json_out,
        f"Created {s.store_path}\nserver id {server_id}\nepoch     {epoch}",
    )


@app.command()
def verify(
    quick: Annotated[
        bool, typer.Option("--quick", help="Check file sizes only; do not re-hash every file.")
    ] = False,
    config: ConfigOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """Full consistency check of the live store (integrity, FKs, blob files, manifests)."""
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
                rep = verify_connection(conn, s.blobs_dir, full=not quick)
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
            data["storage"] = store.blobs.storage()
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
    human = f"Backup ok: snapshot {res['snapshot_id']} ({res['manifest']['projects']} projects)"
    skipped = res["manifest"].get("skipped_blobs") or []
    if skipped:
        human += (
            f"\n{len(skipped)} large file version(s) "
            f"({human_bytes(sum(b['size'] for b in skipped))}) were not backed up "
            "(the backup destination refused them); they are retried on every backup"
        )
    _emit(res, json_out, human)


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
        f"server {m.get('server_id')}"
        + (
            f"\n  {len(checked['skipped'])} large file version(s) were not in this backup"
            if checked["skipped"]
            else ""
        ),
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
    human = (
        f"Restored. New server epoch {res['server_epoch']}.\n"
        f"Previous store copy: {res['previous_store_copy']}\n"
        "Every client must now run 'offgit rebaseline' in each worktree."
    )
    if res["dropped"]:
        human += (
            "\nThe backup did not contain these large files; they were unregistered "
            "(clients keep their local copies):\n"
            + "\n".join(f"  {d['project']}: {d['path']}" for d in res["dropped"])
        )
    _emit(res, json_out, human)


@app.command()
def gc(
    min_age_days: Annotated[
        float,
        typer.Option("--min-age-days", help="Keep unreferenced/partial files younger than this."),
    ] = 7.0,
    config: ConfigOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """Free space: delete dropped old versions, unreferenced files and stale partial uploads."""
    from offgit.server.locks import LockBusy
    from offgit.server.store import Store

    s = _settings(config)
    store = Store(s)
    try:
        res = store.gc(min_age_seconds=min_age_days * 86400, timeout=s.lock_timeout_seconds)
    except LockBusy:
        _fail("transfers are in progress; try again later")
    finally:
        store.close()
    _emit(
        res,
        json_out,
        f"Removed {res['pruned_files']} dropped, {res['orphan_files']} unreferenced and "
        f"{res['temp_files']} partial file(s); freed {human_bytes(res['freed_bytes'])}",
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


# ----------------------------------------------------------------------------- devices


@app.command()
def add(
    target: Annotated[
        str, typer.Argument(help="Device to add: HOST or USER@HOST (as you'd ssh to it).")
    ],
    name: Annotated[
        str | None, typer.Option("--name", help="Device name (default: host name).")
    ] = None,
    port: Annotated[
        int | None, typer.Option("--port", "-p", help="SSH port of the device.")
    ] = None,
    server_host: Annotated[
        str | None,
        typer.Option(
            "--server-host", help="Name the device uses to reach this server (default: hostname)."
        ),
    ] = None,
    server_port: Annotated[
        int | None, typer.Option("--server-port", help="SSH port of this server.")
    ] = None,
    no_configure: Annotated[
        bool,
        typer.Option("--no-configure", help="Only authorize the key; don't run offgit configure."),
    ] = False,
    service_user: Annotated[str, typer.Option("--service-user", hidden=True)] = SERVICE_USER,
    authorized_keys: Annotated[Path | None, typer.Option("--authorized-keys", hidden=True)] = None,
    server_binary: Annotated[str | None, typer.Option("--server-binary", hidden=True)] = None,
    host_key: Annotated[
        str, typer.Option("--host-key", hidden=True)
    ] = "/etc/ssh/ssh_host_ed25519_key.pub",
    json_out: JsonOpt = False,
) -> None:
    """Add a device using your saved SSH access to it: key, authorization, host key, config."""
    from offgit.server.devices import DeviceError, add_device

    if os.geteuid() == 0 and os.environ.get("SUDO_USER"):
        typer.echo(
            "offgitd: note: running as root uses root's SSH setup; run 'offgitd add' "
            "without sudo to use your own (offgitd asks for sudo only when needed)",
            err=True,
        )
    try:
        res = add_device(
            target,
            name=name,
            port=port,
            server_host=server_host,
            server_port=server_port,
            service_user=service_user,
            authorized_keys=authorized_keys,
            server_binary=server_binary,
            host_key_file=host_key,
            configure=not no_configure,
        )
    except (DeviceError, OSError) as exc:
        _fail(str(exc), 2)
    if json_out:
        _emit(res.to_dict(), True, "")
        raise typer.Exit(0 if res.configured in ("ok", "skipped") else 1)
    lines = [
        f"✓ {res.name}: key {res.key} on {res.target} ({res.fingerprint})",
        f"✓ authorized for '{service_user}' ({res.authorized}), locked to 'offgitd rpc'",
    ]
    kh = {
        "added": "✓ server host key pinned on the device",
        "present": "✓ server host key already known on the device",
        "conflict": "! the device already has a DIFFERENT host key for this server; fix its known_hosts",
        "skipped": "! server host key not found; pin it on the device manually",
    }
    lines.append(kh.get(res.known_hosts, kh["skipped"]))
    if res.configured == "ok":
        lines.append(f"✓ offgit configured on the device ({res.client})")
        lines.append(f"Done. On {res.name}: cd <project> && offgit pull")
    elif res.configured == "failed":
        lines.append(f"! offgit configure failed on the device: {res.detail}")
        lines.append(f"  run on the device: {res.configure_hint}")
    elif res.configured == "not-installed":
        lines.append("! offgit is not installed on the device. On the device run:")
        lines.append("    uv tool install offgit   # or: pipx install offgit")
        lines.append(f"    {res.configure_hint}")
    else:
        lines.append(f"  next, on the device: {res.configure_hint}")
    typer.echo("\n".join(lines))
    raise typer.Exit(1 if res.configured == "failed" else 0)


def _keys_path(service_user: str, authorized_keys: Path | None) -> Path:
    from offgit.server.devices import DeviceError, default_authorized_keys

    try:
        return authorized_keys or default_authorized_keys(service_user)
    except (DeviceError, OSError) as exc:
        _fail(str(exc), 2)
        raise  # unreachable


@app.command()
def devices(
    service_user: Annotated[str, typer.Option("--service-user", hidden=True)] = SERVICE_USER,
    authorized_keys: Annotated[Path | None, typer.Option("--authorized-keys", hidden=True)] = None,
    json_out: JsonOpt = False,
) -> None:
    """List devices authorized to sync with this server."""
    from offgit.server.devices import DeviceError, run_keys_op

    path = _keys_path(service_user, authorized_keys)
    try:
        items = run_keys_op("list", path, service_user, None)
    except (DeviceError, OSError) as exc:
        _fail(str(exc))
    human = "\n".join(
        f"{d['name']:<24} {d['keytype']:<12} {d['fingerprint']}"
        + ("" if d["restricted"] else "  (NOT restricted)")
        for d in items
    )
    _emit(items, json_out, human or "(no devices; add one with: offgitd add USER@HOST)")


@app.command()
def remove(
    name: Annotated[str, typer.Argument(help="Device name, as shown by 'offgitd devices'.")],
    service_user: Annotated[str, typer.Option("--service-user", hidden=True)] = SERVICE_USER,
    authorized_keys: Annotated[Path | None, typer.Option("--authorized-keys", hidden=True)] = None,
) -> None:
    """Revoke a device's access (its files and the server's history are untouched)."""
    from offgit.server.devices import DeviceError, run_keys_op, validate_label

    path = _keys_path(service_user, authorized_keys)
    try:
        validate_label(name)
        n = run_keys_op("remove", path, service_user, None, label=name)
    except (DeviceError, OSError) as exc:
        _fail(str(exc), 2)
    if not n:
        _fail(f"no device named {name!r} (see: offgitd devices)", 2)
    typer.echo(f"✓ removed {name} ({n} key{'s' if n != 1 else ''})")


keys_app = typer.Typer(help="Low-level authorized_keys operations (used by add/remove via sudo).")
app.add_typer(keys_app, name="keys", hidden=True)


def _keys_result(result: Any) -> None:
    typer.echo(json.dumps({"result": result}))


@keys_app.command("add")
def keys_add_cmd(
    authorized_keys: Annotated[Path, typer.Option("--authorized-keys")],
    label: Annotated[str, typer.Option("--label")],
    command: Annotated[str, typer.Option("--command")],
) -> None:
    from offgit.server.devices import DeviceError, keys_add, parse_public_key, validate_label

    try:
        if not command.endswith(" rpc") or '"' in command or "\\" in command:
            raise DeviceError("refusing an unexpected forced command")
        key = parse_public_key(sys.stdin.read(20000))
        _keys_result(keys_add(authorized_keys, key, validate_label(label), command))
    except (DeviceError, OSError) as exc:
        _fail(str(exc), 2)


@keys_app.command("remove")
def keys_remove_cmd(
    authorized_keys: Annotated[Path, typer.Option("--authorized-keys")],
    label: Annotated[str, typer.Option("--label")],
) -> None:
    from offgit.server.devices import DeviceError, keys_remove, validate_label

    try:
        _keys_result(keys_remove(authorized_keys, validate_label(label)))
    except (DeviceError, OSError) as exc:
        _fail(str(exc), 2)


@keys_app.command("list")
def keys_list_cmd(authorized_keys: Annotated[Path, typer.Option("--authorized-keys")]) -> None:
    from offgit.server.devices import keys_list

    _keys_result(keys_list(authorized_keys))


# ------------------------------------------------------------------------------ update


@app.command()
def update(
    check: Annotated[
        bool, typer.Option("--check", help="Only report whether an update exists.")
    ] = False,
    version: Annotated[str | None, typer.Option("--version", help="Install this version.")] = None,
    force: Annotated[bool, typer.Option("--force", help="Reinstall even if up to date.")] = False,
) -> None:
    """Upgrade this server to the latest offgit release (snapshots the store first)."""
    from offgit.updater import (
        UpdateError,
        is_managed_server_install,
        is_newer,
        latest_version,
        server_installer,
        validate_version,
    )

    try:
        target = validate_version(version) if version else latest_version()
    except UpdateError as exc:
        _fail(str(exc), 3)
    newer = is_newer(target, __version__)
    typer.echo(f"offgitd {__version__} installed; latest is {target}")
    if check:
        raise typer.Exit(0)
    if not (newer or force or version):
        typer.echo("✓ already up to date")
        raise typer.Exit(0)
    if not is_managed_server_install():
        _fail(
            "this offgitd was not installed by the offgit server installer (/opt/offgit/venv); "
            "upgrade it with the tool you installed it with",
            2,
        )
    if os.geteuid() != 0:
        exe = (
            sys.argv[0]
            if os.path.isabs(sys.argv[0])
            else (shutil.which(sys.argv[0]) or sys.argv[0])
        )
        os.execvp("sudo", ["sudo", "--", exe, *sys.argv[1:]])  # noqa: S606
    try:
        script = server_installer(target)
    except UpdateError as exc:
        _fail(str(exc), 3)
    os.umask(0o022)  # offgitd runs with 077; installed application files must stay world-readable
    proc = subprocess.run(
        ["bash", "-s", "--", "--version", f"v{target}"], input=script, check=False
    )
    if proc.returncode != 0:
        _fail(f"installer failed (exit {proc.returncode}); the previous version keeps running", 1)
    typer.echo(f"✓ offgitd updated to {target}")


@app.command("version")
def version_cmd() -> None:
    """Show the offgitd version."""
    typer.echo(f"offgitd {__version__}")


@app.command("help")
def help_cmd(ctx: typer.Context) -> None:
    """Show this help."""
    assert ctx.parent is not None
    typer.echo(ctx.parent.get_help())


def main() -> None:
    app(prog_name="offgitd")


if __name__ == "__main__":  # pragma: no cover
    main()
