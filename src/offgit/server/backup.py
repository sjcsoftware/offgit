"""Consistent snapshots and encrypted, versioned off-site backups via restic.

Flow (``offgitd backup``):

1. exclusive ``backup.lock`` (no overlapping backup/forget/restore)
2. shared ``maintenance.lock`` and ``blobs.lock`` only while the SQLite
   online-backup API copies the live store into a private staging directory and
   the snapshot's blob files are hard-linked into ``blobs/`` (no long write lock;
   blob files are immutable, so links cost no space)
3. verify the copy (integrity, foreign keys, schema, blob files, manifests)
4. write ``manifest.json`` (from the same snapshot) and publish the stage
5. ``restic backup --json`` the stage; success only when restic exits 0 and
   the reported snapshot is listed by ``restic snapshots``.  If that fails and
   the stage holds files over ``sizes.LARGE_FILE_BYTES`` (the cloud drive may be
   full or refuse them), the stage is rebuilt without them and backed up once
   more.  The skipped files are listed in ``manifest.json`` and the health file
   (``offgitd backup-status``) and are tried again on every later backup.
6. record health atomically (outside the DB); always remove the stage
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from offgit import __version__, sizes
from offgit.server.health import read_health, write_health
from offgit.server.locks import LockBusy, flock
from offgit.server.schema import connect, file_sha256, utcnow, verify_connection
from offgit.server.settings import ServerSettings

STAGE_DB = "store.sqlite3"
STAGE_MANIFEST = "manifest.json"
STAGE_BLOBS = "blobs"
BACKUP_FORMAT = "offgit-backup-v1"

Runner = Callable[..., subprocess.CompletedProcess[str]]


class BackupError(Exception):
    pass


# ---------------------------------------------------------------------------
# snapshots


def _link_or_copy(src: Path, dst: Path) -> None:
    try:
        os.link(src, dst)
    except OSError:
        shutil.copyfile(src, dst)
        os.chmod(dst, 0o600)


def create_snapshot(
    settings: ServerSettings, destination: Path, *, skip_large: bool = False
) -> dict[str, Any]:
    """Write a verified standalone copy of the store, its blob files and a manifest.

    With ``skip_large`` the files of blobs over ``sizes.LARGE_FILE_BYTES`` are left
    out (and listed in the manifest as ``skipped_blobs``).
    """
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(destination, 0o700)
    if any(destination.iterdir()):
        raise BackupError(f"snapshot destination {destination} is not empty")
    if not settings.store_path.exists():
        raise BackupError("store does not exist")
    db_path = destination / STAGE_DB
    blob_dir = destination / STAGE_BLOBS
    skipped: list[dict[str, Any]] = []
    old = os.umask(0o077)
    try:
        with (
            flock(
                settings.locks_dir / "maintenance.lock",
                exclusive=False,
                timeout=settings.lock_timeout_seconds,
            ),
            flock(
                settings.locks_dir / "blobs.lock",
                exclusive=False,
                timeout=settings.lock_timeout_seconds,
            ),
        ):
            src = connect(settings.store_path, busy_timeout_ms=settings.busy_timeout_ms)
            dst = sqlite3.connect(str(db_path))
            try:
                src.backup(dst, pages=256, sleep=0.005)
                # blob files are only deleted under the exclusive blobs.lock we now block,
                # so every live blob of the snapshot is still on disk
                live = dst.execute(
                    "SELECT sha256, size FROM blobs WHERE pruned_at IS NULL ORDER BY sha256"
                ).fetchall()
            finally:
                src.close()
                dst.close()
            blob_dir.mkdir(mode=0o700)
            for sha, size in live:
                if skip_large and size > sizes.LARGE_FILE_BYTES:
                    skipped.append({"sha256": sha, "size": size})
                    continue
                target = blob_dir / sha[:2]
                target.mkdir(mode=0o700, exist_ok=True)
                try:
                    _link_or_copy(settings.blobs_dir / sha[:2] / sha, target / sha)
                except FileNotFoundError as exc:
                    raise BackupError(f"blob file {sha[:12]} is missing from the store") from exc
    except LockBusy as exc:
        raise BackupError("store is in maintenance (restore/migrate running)") from exc
    except sqlite3.Error as exc:
        raise BackupError(f"SQLite online backup failed: {exc}") from exc
    finally:
        os.umask(old)

    conn = connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = DELETE")  # standalone file, no sidecars
        report = verify_connection(conn, blob_dir, missing_ok=bool(skipped))
        present = {f.name for d in blob_dir.iterdir() for f in d.iterdir()}
        missing = [b["sha256"] for b in skipped if b["sha256"] in present]
        if missing:
            raise BackupError("snapshot staging is inconsistent")
        if not report.ok:
            raise BackupError("snapshot verification failed: " + "; ".join(report.problems[:5]))
        projects = conn.execute(
            "SELECT canonical_remote, revision FROM projects ORDER BY canonical_remote"
        ).fetchall()
    finally:
        conn.close()
    os.chmod(db_path, 0o600)
    manifest = {
        "format": BACKUP_FORMAT,
        "offgit_version": __version__,
        "schema_version": report.schema_version,
        "server_id": report.server_id,
        "server_epoch": report.server_epoch,
        "captured_at": utcnow(),
        "projects": len(projects),
        "revisions": {c: r for c, r in projects},
        "blobs": report.blobs,
        "blob_bytes": report.blob_bytes,
        "blob_dir": STAGE_BLOBS,
        "skipped_blobs": skipped,
        "db_file": STAGE_DB,
        "db_sha256": file_sha256(db_path),
        "db_size": db_path.stat().st_size,
    }
    mpath = destination / STAGE_MANIFEST
    fd = os.open(mpath, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2, sort_keys=True)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    _fsync_dir(destination)
    return manifest


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# restic plumbing

_SECRET_FIELD = re.compile(
    r'(?i)("?(?:access_token|refresh_token|token|password|client_secret)"?\s*[:=]\s*)("[^"]*"|\S+)'
)
_URL_USERINFO = re.compile(r"(?i)(https?://)[^/@\s]+@")


def redact(text: str, limit: int = 2000) -> str:
    text = _SECRET_FIELD.sub(lambda m: m.group(1) + "***", text)
    text = _URL_USERINFO.sub(lambda m: m.group(1) + "***@", text)
    text = text.strip()
    return text[:limit] + ("…" if len(text) > limit else "")


def restic_env(settings: ServerSettings) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "XDG_CACHE_HOME")
    }
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["RESTIC_REPOSITORY"] = settings.backup.repository
    env["RESTIC_PASSWORD_FILE"] = str(settings.password_file)
    if settings.backup.rclone_config:
        env["RCLONE_CONFIG"] = settings.backup.rclone_config
    return env


def _restic(
    settings: ServerSettings, args: Sequence[str], runner: Runner, *, timeout: int | None = None
) -> subprocess.CompletedProcess[str]:
    argv = [settings.backup.restic_bin, *args]
    try:
        return runner(
            argv,
            env=restic_env(settings),
            capture_output=True,
            text=True,
            timeout=timeout or settings.backup.timeout_seconds,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:
        raise BackupError(f"restic executable not found: {settings.backup.restic_bin}") from exc
    except subprocess.TimeoutExpired as exc:
        raise BackupError(f"restic {args[0]} timed out") from exc


def _check_password_file(settings: ServerSettings) -> None:
    pf = settings.password_file
    try:
        st = pf.stat()
    except FileNotFoundError as exc:
        raise BackupError(
            f"restic password file {pf} is missing; run 'offgitd backup-init'"
        ) from exc
    if st.st_mode & 0o077:
        raise BackupError(f"restic password file {pf} must be mode 0600")


def repository_id(settings: ServerSettings, runner: Runner) -> str:
    proc = _restic(settings, ["cat", "config", "--json", "--no-lock"], runner, timeout=300)
    if proc.returncode != 0:
        raise BackupError("cannot read restic repository config: " + redact(proc.stderr))
    try:
        cfg = json.loads(proc.stdout)
        rid = cfg["id"]
    except (ValueError, KeyError, TypeError) as exc:
        raise BackupError("unexpected output from 'restic cat config'") from exc
    if not isinstance(rid, str) or not re.match(r"^[0-9a-f]{64}$", rid):
        raise BackupError("unexpected restic repository id")
    return rid


def check_repository(settings: ServerSettings, runner: Runner) -> str:
    _check_password_file(settings)
    try:
        expected = settings.repo_id_path.read_text(encoding="utf-8").strip()
    except FileNotFoundError as exc:
        raise BackupError(
            "backup repository identity not recorded; run 'offgitd backup-init' "
            "(or 'backup-init --adopt-existing' for an existing repository)"
        ) from exc
    actual = repository_id(settings, runner)
    if actual != expected:
        raise BackupError(
            "restic repository identity does not match the recorded one; refusing to back up "
            "to an unexpected destination"
        )
    return actual


def backup_init(
    settings: ServerSettings, *, adopt_existing: bool, runner: Runner = subprocess.run
) -> dict[str, Any]:
    """Explicit one-time admin action: create password file (if absent) and init/adopt repo."""
    with flock(settings.locks_dir / "backup.lock", exclusive=True, timeout=0):
        pf = settings.password_file
        created_password = False
        if not pf.exists():
            pf.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(pf, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as fh:
                fh.write(secrets.token_urlsafe(48) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            created_password = True
        _check_password_file(settings)
        if not adopt_existing:
            proc = _restic(settings, ["init"], runner, timeout=600)
            if proc.returncode != 0:
                raise BackupError(
                    "restic init failed (use --adopt-existing if the repository already exists): "
                    + redact(proc.stderr)
                )
        rid = repository_id(settings, runner)
        from offgit.config import atomic_write_private

        atomic_write_private(settings.repo_id_path, rid + "\n")
    return {
        "repository_id": rid,
        "created_password_file": created_password,
        "password_file": str(pf),
    }


def _parse_snapshot_id(stdout: str) -> str | None:
    snapshot_id = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if isinstance(msg, dict) and msg.get("message_type") == "summary":
            sid = msg.get("snapshot_id")
            if isinstance(sid, str) and re.match(r"^[0-9a-f]{8,64}$", sid):
                snapshot_id = sid
    return snapshot_id


def run_backup(settings: ServerSettings, *, runner: Runner = subprocess.run) -> dict[str, Any]:
    try:
        lock = flock(settings.locks_dir / "backup.lock", exclusive=True, timeout=0)
        lock.__enter__()
    except LockBusy as exc:
        raise BackupError("another backup/maintenance job is running") from exc
    health = read_health(settings.health_path)
    if health.get("corrupt"):
        health = {}
    health["last_attempt_at"] = utcnow()
    stage = settings.stage_dir
    tmp = settings.data_dir / f"backup-stage.tmp-{secrets.token_hex(4)}"
    try:
        try:
            repo_id = check_repository(settings, runner)
            _cleanup_stage(settings)
            manifest = create_snapshot(settings, tmp)
            os.replace(tmp, stage)
            _fsync_dir(settings.data_dir)
            try:
                proc = _restic_backup(settings, stage, runner)
            except BackupError as first:
                if not any(
                    b > sizes.LARGE_FILE_BYTES for b in _stage_blob_sizes(stage / STAGE_BLOBS)
                ):
                    raise
                # The cloud side may refuse or run out of room for very large files:
                # back up everything else now and try the large files again next time.
                _cleanup_stage(settings)
                manifest = create_snapshot(settings, tmp, skip_large=True)
                os.replace(tmp, stage)
                _fsync_dir(settings.data_dir)
                try:
                    proc = _restic_backup(settings, stage, runner)
                except BackupError:
                    raise first from None
            snapshot_id = _parse_snapshot_id(proc.stdout)
            if not snapshot_id:
                raise BackupError("restic did not report a snapshot id")
            verify = _restic(settings, ["snapshots", "--json", snapshot_id], runner, timeout=600)
            if verify.returncode != 0:
                raise BackupError("could not list the new snapshot: " + redact(verify.stderr))
            try:
                listed = json.loads(verify.stdout or "[]")
            except ValueError as exc:
                raise BackupError("unexpected output from 'restic snapshots'") from exc
            if not any(
                isinstance(s, dict)
                and (s.get("id", "").startswith(snapshot_id) or s.get("short_id") == snapshot_id)
                for s in listed
            ):
                raise BackupError("new snapshot is not listed by restic")
        except BackupError as exc:
            health.update({"last_result": "failed", "last_error": redact(str(exc))})
            write_health(settings.health_path, health)
            raise
        except Exception as exc:
            health.update(
                {"last_result": "failed", "last_error": redact(f"{type(exc).__name__}: {exc}")}
            )
            write_health(settings.health_path, health)
            raise BackupError(f"backup failed: {type(exc).__name__}") from exc
        skipped = manifest.get("skipped_blobs") or []
        health.update(
            {
                "last_result": "ok",
                "last_error": None,
                "skipped_large": {
                    "count": len(skipped),
                    "bytes": sum(b["size"] for b in skipped),
                },
                "last_success_at": utcnow(),
                "snapshot_id": snapshot_id,
                "repository_id": repo_id,
                "captured_at": manifest["captured_at"],
                "captured_revisions": manifest["revisions"],
                "db_sha256": manifest["db_sha256"],
                "server_epoch": manifest["server_epoch"],
            }
        )
        write_health(settings.health_path, health)
        return {"snapshot_id": snapshot_id, "manifest": manifest}
    finally:
        _cleanup_stage(settings)
        with contextlib.suppress(Exception):
            shutil.rmtree(tmp, ignore_errors=True)
        lock.__exit__(None, None, None)


def _restic_backup(
    settings: ServerSettings, stage: Path, runner: Runner
) -> subprocess.CompletedProcess[str]:
    proc = _restic(
        settings,
        [
            "backup",
            "--json",
            "--tag", settings.backup.tag,
            "--host", settings.backup.host_tag,
            str(stage),
        ],
        runner,
    )  # fmt: skip
    if proc.returncode != 0:
        kind = "incomplete snapshot" if proc.returncode == 3 else f"exit {proc.returncode}"
        raise BackupError(f"restic backup failed ({kind}): " + redact(proc.stderr))
    return proc


def _stage_blob_sizes(blob_dir: Path) -> list[int]:
    if not blob_dir.is_dir():
        return []
    return [f.stat().st_size for d in blob_dir.iterdir() for f in d.iterdir()]


def _cleanup_stage(settings: ServerSettings) -> None:
    shutil.rmtree(settings.stage_dir, ignore_errors=True)
    for leftover in settings.data_dir.glob("backup-stage.tmp-*"):
        shutil.rmtree(leftover, ignore_errors=True)


def forget(
    settings: ServerSettings, *, prune: bool, dry_run: bool, runner: Runner = subprocess.run
) -> str:
    health = read_health(settings.health_path)
    if health.get("last_result") != "ok":
        raise BackupError("refusing retention: the most recent backup did not succeed")
    b = settings.backup
    args = [
        "forget",
        "--tag", b.tag,
        "--host", b.host_tag,
        "--keep-hourly", str(b.keep_hourly),
        "--keep-daily", str(b.keep_daily),
        "--keep-weekly", str(b.keep_weekly),
        "--keep-monthly", str(b.keep_monthly),
    ]  # fmt: skip
    if dry_run:
        args.append("--dry-run")
    elif prune:
        args.append("--prune")
    if not any([b.keep_hourly, b.keep_daily, b.keep_weekly, b.keep_monthly]):
        raise BackupError("retention policy keeps nothing; refusing")
    with flock(settings.locks_dir / "backup.lock", exclusive=True, timeout=0):
        check_repository(settings, runner)
        proc = _restic(settings, args, runner)
    if proc.returncode != 0:
        raise BackupError("restic forget failed: " + redact(proc.stderr))
    return proc.stdout


def check(
    settings: ServerSettings, *, read_data_subset: str | None, runner: Runner = subprocess.run
) -> str:
    args = ["check"]
    if read_data_subset:
        if not re.match(r"^([0-9]{1,3}(\.[0-9]+)?%|[0-9]+/[0-9]+)$", read_data_subset):
            raise BackupError("invalid --read-data-subset")
        args.append(f"--read-data-subset={read_data_subset}")
    with flock(settings.locks_dir / "backup.lock", exclusive=True, timeout=0):
        check_repository(settings, runner)
        proc = _restic(settings, args, runner)
    if proc.returncode != 0:
        raise BackupError("restic check failed: " + redact(proc.stderr + proc.stdout))
    return proc.stdout
