"""SQLite connection setup, store creation, schema checks and full verification."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from offgit.identity import project_key
from offgit.paths import validate_rel_path
from offgit.server.migrations import LATEST, MIGRATIONS

SCHEMA_VERSION = LATEST
MIN_SQLITE = (3, 37, 0)  # STRICT tables


class StoreError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def utcnow() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def check_sqlite_version() -> None:
    if sqlite3.sqlite_version_info < MIN_SQLITE:
        raise StoreError(
            "sqlite_too_old",
            f"SQLite {sqlite3.sqlite_version} is too old; offgit needs >= 3.37",
        )


def connect(
    path: Path, *, busy_timeout_ms: int = 5000, readonly: bool = False
) -> sqlite3.Connection:
    check_sqlite_version()
    if readonly:
        uri = f"file:{path}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=busy_timeout_ms / 1000)
    else:
        conn = sqlite3.connect(str(path), isolation_level=None, timeout=busy_timeout_ms / 1000)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    if not readonly:
        conn.execute("PRAGMA synchronous = FULL")
    return conn


def open_store(path: Path, *, busy_timeout_ms: int = 5000) -> sqlite3.Connection:
    if not path.exists():
        raise StoreError(
            "server_not_initialized",
            "offgit store does not exist; run 'offgit-server init-store' as the offgit user",
        )
    conn = connect(path, busy_timeout_ms=busy_timeout_ms)
    try:
        check_schema(conn)
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        if mode.lower() != "wal":
            raise StoreError("invalid_store", f"store journal_mode is {mode}, expected wal")
    except BaseException:
        conn.close()
        raise
    return conn


def check_schema(conn: sqlite3.Connection) -> int:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version == 0:
        raise StoreError("invalid_store", "database is not an offgit store (user_version 0)")
    if version > SCHEMA_VERSION:
        raise StoreError(
            "schema_too_new",
            f"store schema {version} is newer than this offgit ({SCHEMA_VERSION}); upgrade offgit",
        )
    if version < SCHEMA_VERSION:
        raise StoreError(
            "migration_required",
            f"store schema {version} needs migration to {SCHEMA_VERSION}; "
            "run 'offgit-server migrate' (it backs up first)",
        )
    meta = dict(conn.execute("SELECT key, value FROM server_meta").fetchall())
    for key in ("server_id", "server_epoch", "schema_version"):
        if key not in meta:
            raise StoreError("invalid_store", f"server_meta is missing {key}")
    if meta["schema_version"] != str(version):
        raise StoreError("invalid_store", "server_meta schema_version disagrees with user_version")
    return int(version)


def init_store(path: Path) -> tuple[str, str]:
    """Create a new, empty store. Refuses to touch an existing file."""
    check_sqlite_version()
    if path.exists():
        raise StoreError("store_exists", f"{path} already exists; refusing to overwrite")
    old_umask = os.umask(0o077)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        conn = connect(path)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            server_id, epoch = str(uuid.uuid4()), str(uuid.uuid4())
            conn.execute("BEGIN IMMEDIATE")
            for version in sorted(MIGRATIONS):
                for stmt in _split_sql(MIGRATIONS[version]):
                    conn.execute(stmt)
            conn.executemany(
                "INSERT INTO server_meta(key, value) VALUES (?, ?)",
                [
                    ("server_id", server_id),
                    ("server_epoch", epoch),
                    ("schema_version", str(SCHEMA_VERSION)),
                    ("created_at", utcnow()),
                ],
            )
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.execute("COMMIT")
        finally:
            conn.close()
        os.chmod(path, 0o600)
    finally:
        os.umask(old_umask)
    return server_id, epoch


def _split_sql(script: str) -> list[str]:
    return [s.strip() for s in script.split(";") if s.strip()]


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class VerifyReport:
    ok: bool = True
    problems: list[str] = field(default_factory=list)
    projects: int = 0
    revisions: int = 0
    blobs: int = 0
    blob_bytes: int = 0
    schema_version: int = 0
    server_id: str | None = None
    server_epoch: str | None = None

    def fail(self, msg: str) -> None:
        self.ok = False
        if len(self.problems) < 200:
            self.problems.append(msg)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "problems": self.problems,
            "projects": self.projects,
            "revisions": self.revisions,
            "blobs": self.blobs,
            "blob_bytes": self.blob_bytes,
            "schema_version": self.schema_version,
            "server_id": self.server_id,
            "server_epoch": self.server_epoch,
        }


def verify_connection(conn: sqlite3.Connection) -> VerifyReport:
    """Full consistency check: SQLite integrity, FKs, schema, blob digests, manifests."""
    rep = VerifyReport()
    integrity = conn.execute("PRAGMA integrity_check").fetchall()
    if integrity != [("ok",)]:
        rep.fail(f"integrity_check: {integrity[:5]}")
        return rep
    fk = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk:
        rep.fail(f"foreign_key_check: {len(fk)} violations")
    try:
        rep.schema_version = check_schema(conn)
    except StoreError as exc:
        rep.fail(exc.message)
        return rep
    meta = dict(conn.execute("SELECT key, value FROM server_meta").fetchall())
    rep.server_id, rep.server_epoch = meta.get("server_id"), meta.get("server_epoch")
    conn.execute("BEGIN")
    try:
        for sha, size, data in conn.execute("SELECT sha256, size, data FROM blobs"):
            rep.blobs += 1
            rep.blob_bytes += size
            if len(data) != size or hashlib.sha256(data).hexdigest() != sha:
                rep.fail(f"blob {sha[:12]} content does not match its digest/size")
        projects = conn.execute("SELECT id, canonical_remote, revision FROM projects").fetchall()
        rep.projects = len(projects)
        for pid, canonical, head in projects:
            if project_key(canonical) != pid:
                rep.fail(f"project {pid[:12]} id does not match canonical identity")
            revs = [
                r[0]
                for r in conn.execute(
                    "SELECT revision FROM revisions WHERE project_id=? ORDER BY revision", (pid,)
                )
            ]
            rep.revisions += len(revs)
            if revs != list(range(1, head + 1)):
                rep.fail(f"project {canonical}: revisions are not contiguous 1..{head}")
            rows = conn.execute(
                "SELECT revision, path, blob_sha256, registered, changed_revision "
                "FROM revision_files WHERE project_id=?",
                (pid,),
            ).fetchall()
            for rev, path, _sha, _reg, changed in rows:
                try:
                    validate_rel_path(path)
                except Exception:
                    rep.fail(f"project {canonical} r{rev}: invalid path stored")
                if changed > rev:
                    rep.fail(f"project {canonical} r{rev}: {path} changed_revision in future")
    finally:
        conn.execute("COMMIT")
    return rep
