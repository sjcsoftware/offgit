"""Install a validated snapshot as the live store (never over a live DB in place).

Lock order: ``backup.lock`` (exclusive) then ``maintenance.lock`` (exclusive).
RPC processes hold ``maintenance.lock`` shared, so taking it exclusively waits
for in-flight requests and blocks new ones until the swap is complete.

A restored store always gets a NEW server epoch so clients detect the
rollback and must ``offgit rebaseline``; the server id is preserved unless
``new_server_id`` is requested.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from offgit.server.backup import BACKUP_FORMAT, STAGE_DB, STAGE_MANIFEST
from offgit.server.locks import LockBusy, flock
from offgit.server.schema import connect, file_sha256, open_store, utcnow, verify_connection
from offgit.server.settings import ServerSettings


class RestoreError(Exception):
    pass


def locate_stage(directory: Path, max_depth: int = 64) -> Path:
    # restic restores the full absolute source path (e.g. var/lib/offgit/backup-stage, or much
    # deeper for custom data_dir / macOS temp dirs), so the bound must be generous.
    """Find the directory holding manifest.json + store.sqlite3 (restic keeps full paths)."""
    directory = directory.resolve()
    if (directory / STAGE_MANIFEST).is_file() and (directory / STAGE_DB).is_file():
        return directory
    found: list[Path] = []
    base_depth = len(directory.parts)
    for root, dirs, files in os.walk(directory, followlinks=False):
        if len(Path(root).parts) - base_depth >= max_depth:
            dirs[:] = []
        if STAGE_MANIFEST in files and STAGE_DB in files:
            found.append(Path(root))
    if not found:
        raise RestoreError(
            f"no offgit backup stage (manifest.json + store.sqlite3) under {directory}"
        )
    if len(found) > 1:
        raise RestoreError(
            "several backup stages found; pass the exact directory: " + ", ".join(map(str, found))
        )
    return found[0]


def validate_stage(stage: Path) -> dict[str, Any]:
    try:
        manifest = json.loads((stage / STAGE_MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RestoreError(f"cannot read {stage / STAGE_MANIFEST}: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != BACKUP_FORMAT:
        raise RestoreError("manifest.json is not an offgit backup manifest")
    db = stage / STAGE_DB
    for suffix in ("-wal", "-shm", "-journal"):
        if Path(str(db) + suffix).exists():
            raise RestoreError(f"backup stage contains a stray {suffix} sidecar; refusing")
    digest = file_sha256(db)
    if digest != manifest.get("db_sha256"):
        raise RestoreError("store.sqlite3 does not match the digest recorded in manifest.json")
    conn = connect(db, readonly=True)
    try:
        report = verify_connection(conn)
    finally:
        conn.close()
    if not report.ok:
        raise RestoreError("backup database failed verification: " + "; ".join(report.problems[:5]))
    if report.server_id != manifest.get("server_id") or report.server_epoch != manifest.get(
        "server_epoch"
    ):
        raise RestoreError("manifest.json server identity does not match the database")
    return {"manifest": manifest, "verify": report.to_dict()}


def restore_store(
    settings: ServerSettings, source: Path, *, new_server_id: bool = False
) -> dict[str, Any]:
    stage = locate_stage(source)
    checked = validate_stage(stage)
    data_dir = settings.data_dir
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    live = settings.store_path
    old_umask = os.umask(0o077)
    try:
        with (
            flock(
                settings.locks_dir / "backup.lock",
                exclusive=True,
                timeout=settings.lock_timeout_seconds,
            ),
            flock(
                settings.locks_dir / "maintenance.lock",
                exclusive=True,
                timeout=settings.lock_timeout_seconds,
            ),
        ):
            tmp = data_dir / f"store.sqlite3.restore-{secrets.token_hex(4)}"
            src = connect(stage / STAGE_DB, readonly=True)
            dst = sqlite3.connect(str(tmp), isolation_level=None)
            try:
                src.backup(dst)
            finally:
                src.close()
            new_epoch = str(uuid.uuid4())
            try:
                dst.execute("PRAGMA journal_mode = WAL")
                dst.execute("PRAGMA foreign_keys = ON")
                dst.execute("BEGIN IMMEDIATE")
                dst.execute("UPDATE server_meta SET value=? WHERE key='server_epoch'", (new_epoch,))
                if new_server_id:
                    dst.execute(
                        "UPDATE server_meta SET value=? WHERE key='server_id'", (str(uuid.uuid4()),)
                    )
                for key, value in (
                    ("restored_at", utcnow()),
                    ("restored_from_captured_at", str(checked["manifest"].get("captured_at"))),
                    ("restored_from_epoch", str(checked["manifest"].get("server_epoch"))),
                ):
                    dst.execute(
                        "INSERT INTO server_meta(key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, value),
                    )
                # stale idempotency records from the old timeline must not be replayed
                dst.execute("DELETE FROM requests")
                dst.execute("COMMIT")
                dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                dst.close()
            for suffix in ("-wal", "-shm"):
                side = Path(str(tmp) + suffix)
                if side.exists() and side.stat().st_size > 0 and suffix == "-wal":
                    raise RestoreError("could not checkpoint the restored database")
                with contextlib.suppress(FileNotFoundError):
                    side.unlink()
            os.chmod(tmp, 0o600)
            fd = os.open(tmp, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

            safety_copy = None
            if live.exists():
                settings.pre_restore_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
                safety_copy = (
                    settings.pre_restore_dir / f"store-{stamp}-{secrets.token_hex(3)}.sqlite3"
                )
                cur = connect(live)
                try:
                    out = sqlite3.connect(str(safety_copy))
                    try:
                        cur.backup(out)
                        out.execute("PRAGMA journal_mode = DELETE")
                    finally:
                        out.close()
                    busy, _log, _ckpt = cur.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    if busy:
                        raise RestoreError("live store is busy; stop other SQLite users and retry")
                finally:
                    cur.close()
                os.chmod(safety_copy, 0o600)
            for suffix in ("-wal", "-shm"):
                with contextlib.suppress(FileNotFoundError):
                    Path(str(live) + suffix).unlink()
            os.replace(tmp, live)
            dfd = os.open(data_dir, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
            conn = open_store(live, busy_timeout_ms=settings.busy_timeout_ms)
            try:
                report = verify_connection(conn)
            finally:
                conn.close()
            if not report.ok:
                raise RestoreError(
                    "restored store failed verification; previous store is at " + str(safety_copy)
                )
    except LockBusy as exc:
        raise RestoreError(
            "could not acquire maintenance locks (active backup or requests)"
        ) from exc
    finally:
        os.umask(old_umask)
    return {
        "stage": str(stage),
        "server_id": report.server_id,
        "server_epoch": report.server_epoch,
        "previous_store_copy": str(safety_copy) if safety_copy else None,
        "projects": report.projects,
        "revisions": report.revisions,
    }
