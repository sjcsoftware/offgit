"""Ordered schema migrations.

``MIGRATIONS[n]`` upgrades a store from ``user_version == n - 1`` to ``n``.
Version 1 is the initial schema (applied by ``offgitd init-store``).  A step is
either an SQL script or a callable ``(conn, blobs_dir)``.  Each step runs inside
one transaction with foreign keys disabled (checked before commit);
``offgitd migrate`` always takes a consistent pre-migration copy first.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

from offgit.server.migrations.v001_initial import SQL as V001
from offgit.server.migrations.v002_blob_files import migrate as migrate_v002

Migration = str | Callable[[sqlite3.Connection, Path], None]

MIGRATIONS: dict[int, Migration] = {1: V001, 2: migrate_v002}
LATEST = max(MIGRATIONS)


def apply_migration(conn: sqlite3.Connection, step: Migration, blobs_dir: Path) -> None:
    if isinstance(step, str):
        for stmt in [s.strip() for s in step.split(";") if s.strip()]:
            conn.execute(stmt)
    else:
        step(conn, blobs_dir)
