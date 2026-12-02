"""Schema version 2: blob bytes move out of SQLite into content-addressed files.

Every existing blob is exported to ``blobs/<aa>/<sha256>`` (verified) and the
``blobs`` table keeps only metadata plus ``pruned_at`` (set when an old version
of a large file is dropped by the retention policy).  Projects gain
``large_keep_versions``.  Runs inside the caller's transaction with foreign
keys disabled.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
from pathlib import Path

SQL_AFTER_EXPORT = """
CREATE TABLE blobs_new (
    sha256     TEXT PRIMARY KEY CHECK (length(sha256) = 64),
    size       INTEGER NOT NULL CHECK (size >= 0),
    created_at TEXT NOT NULL,
    pruned_at  TEXT
) STRICT;
INSERT INTO blobs_new(sha256, size, created_at) SELECT sha256, size, created_at FROM blobs;
DROP TABLE blobs;
ALTER TABLE blobs_new RENAME TO blobs;
ALTER TABLE projects ADD COLUMN large_keep_versions INTEGER NOT NULL DEFAULT 1
    CHECK (large_keep_versions >= 0);
CREATE INDEX revision_files_blob ON revision_files(blob_sha256);
"""


def _export(conn: sqlite3.Connection, blobs_dir: Path) -> None:
    has_data = any(r[1] == "data" for r in conn.execute("PRAGMA table_info(blobs)"))
    if not has_data:
        return
    blobs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    for sha, size, data in conn.execute("SELECT sha256, size, data FROM blobs"):
        if len(data) != size or hashlib.sha256(data).hexdigest() != sha:
            raise ValueError(f"blob {sha[:12]} does not match its digest; run 'offgitd verify'")
        final = blobs_dir / sha[:2] / sha
        try:
            if final.stat().st_size == size:
                continue
        except FileNotFoundError:
            pass
        final.parent.mkdir(mode=0o700, exist_ok=True)
        tmp = final.parent / f".{sha}.{secrets.token_hex(4)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, final)
    dfd = os.open(blobs_dir, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
    for sub in blobs_dir.iterdir():
        if sub.is_dir():
            sfd = os.open(sub, os.O_RDONLY)
            try:
                os.fsync(sfd)
            finally:
                os.close(sfd)


def migrate(conn: sqlite3.Connection, blobs_dir: Path) -> None:
    _export(conn, blobs_dir)
    for stmt in [s.strip() for s in SQL_AFTER_EXPORT.split(";") if s.strip()]:
        conn.execute(stmt)
