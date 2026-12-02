"""Schema migrations with a mandatory consistent pre-migration copy."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

from offgit.server.locks import LockBusy, flock
from offgit.server.migrations import LATEST, MIGRATIONS
from offgit.server.schema import connect
from offgit.server.settings import ServerSettings


class MigrationError(Exception):
    pass


def migrate_store(settings: ServerSettings) -> str:
    if not settings.store_path.exists():
        raise MigrationError("store does not exist")
    try:
        with flock(
            settings.locks_dir / "maintenance.lock",
            exclusive=True,
            timeout=settings.lock_timeout_seconds,
        ):
            conn = connect(settings.store_path, busy_timeout_ms=settings.busy_timeout_ms)
            try:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version == LATEST:
                    return f"store already at schema {LATEST}"
                if version > LATEST or version < 1:
                    raise MigrationError(f"cannot migrate schema {version}")
                settings.pre_restore_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
                copy = settings.pre_restore_dir / f"pre-migrate-v{version}-{stamp}.sqlite3"
                out = sqlite3.connect(str(copy))
                try:
                    conn.backup(out)
                finally:
                    out.close()
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for v in range(version + 1, LATEST + 1):
                        for stmt in [s for s in MIGRATIONS[v].split(";") if s.strip()]:
                            conn.execute(stmt)
                    conn.execute(
                        "UPDATE server_meta SET value=? WHERE key='schema_version'", (str(LATEST),)
                    )
                    conn.execute(f"PRAGMA user_version = {LATEST}")
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            finally:
                conn.close()
    except LockBusy as exc:
        raise MigrationError("store is busy") from exc
    return f"migrated schema {version} -> {LATEST}; pre-migration copy at {copy}"
