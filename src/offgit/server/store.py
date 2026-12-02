"""Authoritative transactional store.

Every mutation: validate request -> ``BEGIN IMMEDIATE`` -> idempotency lookup ->
epoch + project + expected-revision (CAS) + per-path checks -> store missing
blob files (or check uploaded ones) -> new immutable revision + full manifest
-> move head -> mark old large versions pruned -> record request -> ``COMMIT``.
Any exception rolls the whole thing back (a blob file written for a rolled-back
transaction is unreferenced and removed later by ``offgitd gc``).

Blob bytes live in files (:mod:`offgit.server.blobs`); the database holds their
metadata.  Mutations hold ``blobs.lock`` shared; deleting blob files requires it
exclusively, so a file is never removed while a transaction may reference it.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from offgit import __version__, sizes
from offgit.paths import check_collisions
from offgit.protocol import V1_MAX_FILE_BYTES, V1_MAX_INLINE_BYTES, encode_b64
from offgit.server.blobs import BlobStore
from offgit.server.errors import RpcError
from offgit.server.locks import LockBusy, flock
from offgit.server.schema import StoreError, open_store, utcnow
from offgit.server.settings import ServerSettings

REQUEST_RETENTION = 20_000  # most recent idempotency records kept (see docs/protocol.md)
ABANDONED = "abandoned"


def _too_old_client() -> RpcError:
    return RpcError(
        "client_too_old",
        "this project holds files too large for this offgit client; upgrade offgit "
        "(pipx upgrade offgit)",
    )


@dataclass
class Entry:
    path: str
    sha256: str
    size: int
    registered: bool
    changed_revision: int
    changed_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "sha256": self.sha256,
            "size": self.size,
            "registered": self.registered,
            "changed_revision": self.changed_revision,
            "changed_at": self.changed_at,
        }


FaultHook = Callable[[str], None]


class Store:
    def __init__(self, settings: ServerSettings, conn: sqlite3.Connection | None = None) -> None:
        self.settings = settings
        self.conn = conn or open_store(
            settings.store_path, busy_timeout_ms=settings.busy_timeout_ms
        )
        self.fault_hook: FaultHook | None = None
        self.blobs = BlobStore(settings)
        self.request_version = 2
        meta = dict(self.conn.execute("SELECT key, value FROM server_meta").fetchall())
        self.server_id = meta["server_id"]
        self.server_epoch = meta["server_epoch"]

    def close(self) -> None:
        self.conn.close()

    def server_block(self) -> dict[str, str]:
        return {"id": self.server_id, "epoch": self.server_epoch, "version": __version__}

    def _fault(self, phase: str) -> None:
        if self.fault_hook is not None:
            self.fault_hook(phase)

    # ------------------------------------------------------------------ reads

    def _begin_read(self) -> None:
        self.conn.execute("BEGIN")
        # force the read snapshot to start now
        self.conn.execute("SELECT 1 FROM server_meta LIMIT 1").fetchone()

    def _end(self) -> None:
        if self.conn.in_transaction:
            self.conn.execute("COMMIT")

    def _project(self, pid: str) -> tuple[str, int, str, str] | None:
        row = self.conn.execute(
            "SELECT canonical_remote, revision, created_at, updated_at FROM projects WHERE id=?",
            (pid,),
        ).fetchone()
        return row

    def _require_project(self, project: dict[str, str]) -> int:
        row = self._project(project["id"])
        if row is None:
            raise RpcError(
                "project_not_found",
                "project is not registered on this server",
                {"canonical_remote": project["canonical_remote"]},
            )
        if row[0] != project["canonical_remote"]:
            raise RpcError("invalid_project", "project id collides with a different identity")
        return int(row[1])

    def _manifest(self, pid: str, revision: int) -> dict[str, Entry]:
        rows = self.conn.execute(
            "SELECT rf.path, rf.blob_sha256, b.size, rf.registered, rf.changed_revision, "
            "r.timestamp_utc FROM revision_files rf "
            "JOIN blobs b ON b.sha256 = rf.blob_sha256 "
            "JOIN revisions r ON r.project_id = rf.project_id AND r.revision = rf.changed_revision "
            "WHERE rf.project_id=? AND rf.revision=? ORDER BY rf.path",
            (pid, revision),
        ).fetchall()
        return {p: Entry(p, sha, size, bool(reg), chg, ts) for p, sha, size, reg, chg, ts in rows}

    def _blob_row(self, sha: str) -> tuple[int, str | None] | None:
        row = self.conn.execute(
            "SELECT size, pruned_at FROM blobs WHERE sha256=?", (sha,)
        ).fetchone()
        return (int(row[0]), row[1]) if row else None

    def _blob(self, sha: str) -> bytes:
        """Whole verified blob bytes (only used for files small enough to inline)."""
        row = self._blob_row(sha)
        if row is None:
            raise RpcError("integrity_error", "referenced blob is missing")
        if row[1] is not None:
            raise RpcError("blob_pruned", "this old version was dropped by the retention policy")
        return self.blobs.read_verified(sha, row[0])

    def _is_pruned(self, sha: str) -> bool:
        row = self._blob_row(sha)
        return row is not None and row[1] is not None

    def storage(self) -> dict[str, int]:
        st = self.blobs.storage()
        return {k: st[k] for k in ("free_bytes", "reserve_bytes", "available_bytes")}

    def retention_info(self, project: dict[str, str]) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT large_keep_versions FROM projects WHERE id=?", (project["id"],)
        ).fetchone()
        return {
            "keep_versions": int(row[0]) if row else 1,
            "large_file_bytes": sizes.LARGE_FILE_BYTES,
        }

    def manifest(self, project: dict[str, str]) -> dict[str, Any]:
        self._begin_read()
        try:
            row = self._project(project["id"])
            if row is None:
                return {"exists": False, "revision": 0, "manifest": []}
            if row[0] != project["canonical_remote"]:
                raise RpcError("invalid_project", "project id collides with a different identity")
            head = int(row[1])
            entries = self._manifest(project["id"], head)
            return {
                "exists": True,
                "revision": head,
                "manifest": [e.to_dict() for e in entries.values()],
            }
        finally:
            self._end()

    def fetch(
        self, project: dict[str, str], expected_revision: int | None, paths: list[str] | None
    ) -> dict[str, Any]:
        self._begin_read()
        try:
            head = self._require_project(project)
            if expected_revision is not None and expected_revision != head:
                raise RpcError(
                    "revision_changed",
                    "project revision changed since it was inspected",
                    {"expected_revision": expected_revision, "current_revision": head},
                )
            entries = self._manifest(project["id"], head)
            if paths is None:
                wanted = [e for e in entries.values() if e.registered]
            else:
                wanted = []
                for p in paths:
                    e = entries.get(p)
                    if e is None or not e.registered:
                        raise RpcError("not_registered", f"{p} is not registered", {"path": p})
                    wanted.append(e)
            if self.request_version < 2 and (
                any(e.size > V1_MAX_FILE_BYTES for e in wanted)
                or sum(e.size for e in wanted) > V1_MAX_INLINE_BYTES
            ):
                raise _too_old_client()
            # Small files travel inline up to a budget; the client streams the rest (blob_get).
            budget = sizes.INLINE_BUDGET_BYTES if self.request_version >= 2 else V1_MAX_INLINE_BYTES
            contents = []
            for e in wanted:
                item: dict[str, Any] = {"path": e.path, "sha256": e.sha256, "size": e.size}
                if self.request_version < 2 or (
                    e.size <= sizes.INLINE_FILE_BYTES and e.size <= budget
                ):
                    item["data_b64"] = encode_b64(self._blob(e.sha256))
                    budget -= e.size
                contents.append(item)
            return {
                "revision": head,
                "manifest": [e.to_dict() for e in entries.values()],
                "contents": contents,
            }
        finally:
            self._end()

    def get_file(self, project: dict[str, str], revision: int, path: str) -> dict[str, Any]:
        self._begin_read()
        try:
            head = self._require_project(project)
            if revision > head:
                raise RpcError("revision_not_found", f"revision {revision} does not exist")
            entry = self._manifest(project["id"], revision).get(path)
            if entry is None:
                raise RpcError("not_found", f"{path} does not exist at revision {revision}")
            pruned = self._is_pruned(entry.sha256)
            out: dict[str, Any] = {
                "revision": revision,
                "head_revision": head,
                "entry": entry.to_dict(),
            }
            if self.request_version < 2:
                if pruned:
                    raise RpcError(
                        "blob_pruned", "this old version was dropped by the retention policy"
                    )
                if entry.size > V1_MAX_FILE_BYTES:
                    raise _too_old_client()
                out["data_b64"] = encode_b64(self._blob(entry.sha256))
                return out
            out["pruned"] = pruned
            if not pruned and entry.size <= sizes.INLINE_FILE_BYTES:
                out["data_b64"] = encode_b64(self._blob(entry.sha256))
            return out
        finally:
            self._end()

    def history(self, project: dict[str, str], path: str | None, limit: int) -> dict[str, Any]:
        self._begin_read()
        try:
            head = self._require_project(project)
            pid = project["id"]
            params: list[Any] = [pid]
            sql = (
                "SELECT r.revision, r.timestamp_utc, r.device, r.operation FROM revisions r "
                "WHERE r.project_id=? "
            )
            if path is not None:
                sql += (
                    "AND EXISTS (SELECT 1 FROM revision_files rf WHERE rf.project_id=r.project_id "
                    "AND rf.revision=r.revision AND rf.path=? AND rf.changed_revision=r.revision) "
                )
                params.append(path)
            sql += "ORDER BY r.revision DESC LIMIT ?"
            params.append(limit)
            out = []
            for rev, ts, device, op in self.conn.execute(sql, params).fetchall():
                changes = self.conn.execute(
                    "SELECT rf.path, rf.blob_sha256, b.size, rf.registered, "
                    "b.pruned_at IS NOT NULL FROM revision_files rf "
                    "JOIN blobs b ON b.sha256=rf.blob_sha256 "
                    "WHERE rf.project_id=? AND rf.revision=? AND rf.changed_revision=? "
                    "ORDER BY rf.path",
                    (pid, rev, rev),
                ).fetchall()
                out.append(
                    {
                        "revision": rev,
                        "timestamp_utc": ts,
                        "device": device,
                        "operation": op,
                        "changes": [
                            {
                                "path": p,
                                "sha256": s,
                                "size": z,
                                "registered": bool(r),
                                "pruned": bool(pr),
                            }
                            for p, s, z, r, pr in changes
                            if path is None or p == path
                        ],
                    }
                )
            return {"revision": head, "revisions": out}
        finally:
            self._end()

    def projects(self) -> dict[str, Any]:
        self._begin_read()
        try:
            rows = self.conn.execute(
                "SELECT p.id, p.canonical_remote, p.revision, p.updated_at, "
                "COUNT(rf.path), COALESCE(SUM(b.size), 0) FROM projects p "
                "LEFT JOIN revision_files rf ON rf.project_id=p.id AND rf.revision=p.revision "
                "AND rf.registered=1 LEFT JOIN blobs b ON b.sha256=rf.blob_sha256 "
                "GROUP BY p.id ORDER BY p.canonical_remote"
            ).fetchall()
            return {
                "projects": [
                    {
                        "id": pid,
                        "canonical_remote": canon,
                        "revision": rev,
                        "updated_at": upd,
                        "files": n,
                        "bytes": size,
                    }
                    for pid, canon, rev, upd, n, size in rows
                ]
            }
        finally:
            self._end()

    def usage(self) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(size), 0) FROM blobs WHERE pruned_at IS NULL"
        ).fetchone()
        pruned = self.conn.execute("SELECT COUNT(*) FROM blobs WHERE pruned_at IS NOT NULL")
        revs = self.conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0]
        projects = self.conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0]
        return {
            "blobs": row[0],
            "blob_bytes": row[1],
            "pruned_blobs": pruned.fetchone()[0],
            "revisions": revs,
            "projects": projects,
        }

    def blob_status(self, shas: list[str]) -> dict[str, Any]:
        return {"blobs": [self.blobs.status(sha) for sha in shas], "storage": self.storage()}

    # ------------------------------------------------------------- blob files

    @contextmanager
    def blob_lock(self, *, exclusive: bool = False, timeout: float | None = None) -> Iterator[None]:
        with flock(
            self.settings.locks_dir / "blobs.lock",
            exclusive=exclusive,
            timeout=self.settings.lock_timeout_seconds if timeout is None else timeout,
        ):
            yield

    def _store_blobs(self, items: dict[str, tuple[int, bytes | None]]) -> dict[str, int]:
        """Make sure every ``sha -> (size, data|None)`` has a live blob row and file.

        Inline bytes are written (after a free-space check); referenced blobs must
        already be on disk (uploaded with ``blob_put``).  Returns ``sha -> size``.
        """
        missing: dict[str, int] = {}
        for sha, (size, data) in items.items():
            if self.blobs.size_of(sha) == size:
                continue
            if data is None:
                raise RpcError(
                    "blob_missing",
                    "file content was not uploaded (or was removed); retry the command",
                    {"sha256": sha},
                )
            missing[sha] = size
        self.blobs.require_space(sum(missing.values()))
        now = utcnow()
        for sha, (size, data) in items.items():
            if sha in missing and data is not None:
                self.blobs.write_bytes(sha, data)
            row = self._blob_row(sha)
            if row is None:
                self.conn.execute(
                    "INSERT INTO blobs(sha256, size, created_at) VALUES (?, ?, ?)",
                    (sha, size, now),
                )
            elif row[0] != size:
                raise RpcError("integrity_error", "blob size disagrees with the stored blob")
            elif row[1] is not None:
                self.conn.execute("UPDATE blobs SET pruned_at=NULL WHERE sha256=?", (sha,))
        return {sha: size for sha, (size, _d) in items.items()}

    def _mark_pruned(self) -> int:
        """Mark old versions of large files beyond each project's retention as pruned.

        For every path that ever held a large blob, the current version plus
        ``large_keep_versions`` previous versions are kept (a blob shared by several
        paths/projects is kept if any of them keeps it).
        """
        cands = {
            r[0]
            for r in self.conn.execute(
                "SELECT sha256 FROM blobs WHERE size > ? AND pruned_at IS NULL",
                (sizes.LARGE_FILE_BYTES,),
            )
        }
        if not cands:
            return 0
        keep_n = dict(self.conn.execute("SELECT id, large_keep_versions FROM projects").fetchall())
        pairs: set[tuple[str, str]] = set()
        for sha in cands:
            pairs.update(
                self.conn.execute(
                    "SELECT DISTINCT project_id, path FROM revision_files WHERE blob_sha256=?",
                    (sha,),
                ).fetchall()
            )
        keep: set[str] = set()
        for pid, path in pairs:
            limit = int(keep_n.get(pid, 1)) + 1
            seen: list[str] = []
            for (sha,) in self.conn.execute(
                "SELECT blob_sha256 FROM revision_files WHERE project_id=? AND path=? "
                "AND changed_revision=revision ORDER BY revision DESC",
                (pid, path),
            ):
                if sha not in seen:
                    seen.append(sha)
                    if len(seen) >= limit:
                        break
            keep.update(seen)
        drop = sorted(cands - keep)
        now = utcnow()
        self.conn.executemany(
            "UPDATE blobs SET pruned_at=? WHERE sha256=?", [(now, sha) for sha in drop]
        )
        return len(drop)

    def unlink_pruned(self, *, timeout: float = 0) -> int:
        """Delete the files of pruned blobs (skipped when the blob lock is busy; GC retries)."""
        try:
            with self.blob_lock(exclusive=True, timeout=timeout):
                shas = [
                    r[0]
                    for r in self.conn.execute(
                        "SELECT sha256 FROM blobs WHERE pruned_at IS NOT NULL"
                    ).fetchall()
                ]
                return sum(1 for sha in shas if self.blobs.remove(sha))
        except LockBusy:
            return 0

    def gc(self, *, min_age_seconds: float = 7 * 86400, timeout: float = 0) -> dict[str, int]:
        """Delete pruned blob files, unreferenced blob files and stale temporary uploads.

        Files without a database row and leftover temporary/partial files are only
        removed once older than ``min_age_seconds`` (an upload may be in progress).
        Raises ``LockBusy`` when transfers hold the blob lock for ``timeout`` seconds.
        """
        cutoff = time.time() - min_age_seconds
        out = {"pruned_files": 0, "orphan_files": 0, "temp_files": 0, "freed_bytes": 0}

        def old(f: Path) -> int | None:
            try:
                st = f.lstat()
            except FileNotFoundError:
                return None
            return st.st_size if st.st_mtime < cutoff else None

        with self.blob_lock(exclusive=True, timeout=timeout):
            rows = dict(self.conn.execute("SELECT sha256, pruned_at FROM blobs").fetchall())
            for sha, f in list(self.blobs.iter_files()):
                size = f.stat().st_size
                if sha in rows and rows[sha] is not None:
                    key = "pruned_files"
                elif sha not in rows and old(f) is not None:
                    key = "orphan_files"
                else:
                    continue
                f.unlink()
                out[key] += 1
                out["freed_bytes"] += size
            temps = [f for d in (self.blobs.root,) if d.is_dir() for f in d.glob("*/.*.tmp")]
            if self.blobs.uploads.is_dir():
                temps += [f for f in self.blobs.uploads.iterdir() if f.is_file()]
            for f in temps:
                stale = old(f)
                if stale is not None:
                    f.unlink()
                    out["temp_files"] += 1
                    out["freed_bytes"] += stale
        return out

    def reconcile_missing_blobs(self) -> list[dict[str, str]]:
        """Mark blobs whose files are absent as pruned; unregister head paths using them.

        Used after a restore from a backup that skipped large files.  Each affected
        project gets one new ``restore-skip`` revision.  Returns the unregistered paths.
        """
        conn = self.conn
        dropped: list[dict[str, str]] = []
        with self.blob_lock():
            conn.execute("BEGIN IMMEDIATE")
            try:
                missing = {
                    sha
                    for sha, size in conn.execute(
                        "SELECT sha256, size FROM blobs WHERE pruned_at IS NULL"
                    ).fetchall()
                    if self.blobs.size_of(sha) != size
                }
                if missing:
                    now = utcnow()
                    conn.executemany(
                        "UPDATE blobs SET pruned_at=? WHERE sha256=?",
                        [(now, sha) for sha in sorted(missing)],
                    )
                    projects = conn.execute(
                        "SELECT id, canonical_remote, revision FROM projects ORDER BY id"
                    ).fetchall()
                    for pid, canonical, head in projects:
                        base = self._manifest(pid, head)
                        updates = {
                            p: (e.sha256, False)
                            for p, e in base.items()
                            if e.registered and e.sha256 in missing
                        }
                        if not updates:
                            continue
                        req = {
                            "device": "offgitd",
                            "operation": "restore-skip",
                            "request_id": str(uuid.uuid4()),
                        }
                        self._commit_revision(pid, base, head, updates, {}, req)
                        dropped += [{"project": canonical, "path": p} for p in sorted(updates)]
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        return dropped

    # -------------------------------------------------------------- mutations

    def mutate(
        self,
        req: dict[str, Any],
        digest: str,
        apply: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        """Run ``apply`` inside one IMMEDIATE transaction with idempotency bookkeeping."""
        with self.blob_lock():
            result = self._mutate(req, digest, apply)
        if result.get("pruned"):
            self.unlink_pruned()
        return result

    def _mutate(
        self,
        req: dict[str, Any],
        digest: str,
        apply: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            self._fault("after_begin")
            row = conn.execute(
                "SELECT request_digest, response_json, project_id FROM requests WHERE request_id=?",
                (req["request_id"],),
            ).fetchone()
            if row is not None:
                stored_digest, response_json, stored_pid = row
                if stored_digest != digest or stored_pid != req["project"]["id"]:
                    raise RpcError(
                        "request_id_reused",
                        "request_id was already used for a different request",
                    )
                result = json.loads(response_json)
                result["replayed"] = True
                conn.execute("COMMIT")
                return result
            if req["expected_server_epoch"] != self.server_epoch:
                raise RpcError(
                    "epoch_mismatch",
                    "server epoch changed (store was restored or reset); client must rebaseline",
                    {"server_epoch": self.server_epoch},
                )
            result = apply()
            self._fault("before_request_record")
            conn.execute(
                "INSERT INTO requests(request_id, project_id, operation, request_digest, "
                "response_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    req["request_id"],
                    req["project"]["id"],
                    req["operation"],
                    digest,
                    json.dumps(result, separators=(",", ":")),
                    utcnow(),
                ),
            )
            conn.execute(
                "DELETE FROM requests WHERE request_id IN (SELECT request_id FROM requests "
                "ORDER BY created_at DESC LIMIT -1 OFFSET ?)",
                (REQUEST_RETENTION,),
            )
            self._fault("before_commit")
            conn.execute("COMMIT")
            result["replayed"] = False
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    def _cas(self, project: dict[str, str], expected_revision: int) -> int:
        head = self._require_project(project)
        if head != expected_revision:
            raise RpcError(
                "revision_conflict",
                "project changed on the server since it was inspected",
                {"expected_revision": expected_revision, "current_revision": head},
            )
        return head

    def _commit_revision(
        self,
        pid: str,
        base: dict[str, Entry],
        head: int,
        updates: dict[str, tuple[str, bool]],
        blobs: dict[str, tuple[int, bytes | None]],
        req: dict[str, Any],
    ) -> dict[str, Any]:
        """Write a new revision whose manifest is ``base`` with ``updates`` applied.

        ``updates`` maps path -> (sha256, registered); ``blobs`` maps the new content's
        sha256 -> (size, inline bytes or None when uploaded with ``blob_put``).  Returns
        a result dict; if no effective change exists, no revision is created.
        """
        new_rev = head + 1
        changed: list[str] = []
        manifest: dict[str, tuple[str, bool, int]] = {
            p: (e.sha256, e.registered, e.changed_revision) for p, e in base.items()
        }
        for path, (sha, registered) in sorted(updates.items()):
            cur = manifest.get(path)
            if cur is not None and cur[0] == sha and cur[1] == registered:
                continue
            manifest[path] = (sha, registered, new_rev)
            changed.append(path)
        if not changed:
            return {"revision": head, "previous_revision": head, "changed": []}

        registered_paths = [p for p, v in manifest.items() if v[1]]
        limits = self.settings.limits
        try:
            check_collisions(registered_paths)
        except Exception as exc:
            raise RpcError("path_collision", str(exc)) from exc
        if len(registered_paths) > limits["max_paths"]:
            raise RpcError(
                "limit_exceeded",
                f"project would have {len(registered_paths)} paths (limit {limits['max_paths']})",
            )
        blob_sizes: dict[str, int] = {sha: size for sha, (size, _d) in blobs.items()}
        for _p, (sha, reg, _c) in manifest.items():
            if reg and sha not in blob_sizes:
                row = self._blob_row(sha)
                if row is None:
                    raise RpcError("integrity_error", "manifest references a missing blob")
                blob_sizes[sha] = row[0]
        total = sum(blob_sizes[v[0]] for v in manifest.values() if v[1])
        if total > limits["max_project_bytes"]:
            raise RpcError(
                "limit_exceeded",
                f"project would hold {total} bytes (limit {limits['max_project_bytes']})",
            )

        now = utcnow()
        self._store_blobs(blobs)
        self._fault("after_blobs")
        self.conn.execute(
            "INSERT INTO revisions(project_id, revision, timestamp_utc, device, operation, "
            "request_id) VALUES (?, ?, ?, ?, ?, ?)",
            (pid, new_rev, now, req.get("device"), req["operation"], req["request_id"]),
        )
        self._fault("after_revision")
        self.conn.executemany(
            "INSERT INTO revision_files(project_id, revision, path, blob_sha256, registered, "
            "changed_revision) VALUES (?, ?, ?, ?, ?, ?)",
            [(pid, new_rev, p, v[0], int(v[1]), v[2]) for p, v in sorted(manifest.items())],
        )
        self._fault("after_manifest")
        moved = self.conn.execute(
            "UPDATE projects SET revision=?, updated_at=? WHERE id=? AND revision=?",
            (new_rev, now, pid, head),
        )
        if moved.rowcount != 1:
            raise RpcError("revision_conflict", "project head moved during commit")
        self._fault("after_head")
        pruned = self._mark_pruned()
        entries = self._manifest(pid, new_rev)
        return {
            "revision": new_rev,
            "previous_revision": head,
            "changed": changed,
            "manifest": [e.to_dict() for e in entries.values()],
            "pruned": pruned,
        }

    def _with_manifest(self, pid: str, result: dict[str, Any]) -> dict[str, Any]:
        if "manifest" not in result:
            result["manifest"] = [
                e.to_dict() for e in self._manifest(pid, result["revision"]).values()
            ]
        return result

    def op_init(self, req: dict[str, Any], digest: str) -> dict[str, Any]:
        project = req["project"]

        def apply() -> dict[str, Any]:
            if self._project(project["id"]) is not None:
                raise RpcError(
                    "project_exists",
                    "project is already registered on this server",
                    {"canonical_remote": project["canonical_remote"]},
                )
            if (
                self.conn.execute(
                    "SELECT 1 FROM projects WHERE canonical_remote=?",
                    (project["canonical_remote"],),
                ).fetchone()
                is not None
            ):
                raise RpcError("invalid_project", "canonical identity already used")
            now = utcnow()
            # The project row and its first revision are written in one transaction.
            self.conn.execute(
                "INSERT INTO projects(id, canonical_remote, revision, created_at, updated_at) "
                "VALUES (?, ?, 1, ?, ?)",
                (project["id"], project["canonical_remote"], now, now),
            )
            return self._init_revision(project["id"], req)

        return self.mutate(req, digest, apply)

    def _init_revision(self, pid: str, req: dict[str, Any]) -> dict[str, Any]:
        files = req["files"]
        updates = {f["path"]: (f["sha256"], True) for f in files}
        blobs = {f["sha256"]: (f["size"], f["data"]) for f in files}
        try:
            check_collisions(list(updates))
        except Exception as exc:
            raise RpcError("path_collision", str(exc)) from exc
        limits = self.settings.limits
        if len(updates) > limits["max_paths"]:
            raise RpcError("limit_exceeded", "too many paths")
        total = sum(f["size"] for f in files)
        if total > limits["max_project_bytes"]:
            raise RpcError("limit_exceeded", "project content exceeds limit")
        now = utcnow()
        self._store_blobs(blobs)
        self._fault("after_blobs")
        self.conn.execute(
            "INSERT INTO revisions(project_id, revision, timestamp_utc, device, operation, "
            "request_id) VALUES (?, 1, ?, ?, 'init', ?)",
            (pid, now, req.get("device"), req["request_id"]),
        )
        self._fault("after_revision")
        self.conn.executemany(
            "INSERT INTO revision_files(project_id, revision, path, blob_sha256, registered, "
            "changed_revision) VALUES (?, 1, ?, ?, 1, 1)",
            [(pid, p, v[0]) for p, v in sorted(updates.items())],
        )
        self._fault("after_manifest")
        self._fault("after_head")
        pruned = self._mark_pruned()
        entries = self._manifest(pid, 1)
        return {
            "revision": 1,
            "previous_revision": 0,
            "changed": sorted(updates),
            "manifest": [e.to_dict() for e in entries.values()],
            "pruned": pruned,
        }

    def op_push(self, req: dict[str, Any], digest: str) -> dict[str, Any]:
        project = req["project"]

        def apply() -> dict[str, Any]:
            head = self._cas(project, req["expected_revision"])
            base = self._manifest(project["id"], head)
            updates: dict[str, tuple[str, bool]] = {}
            blobs: dict[str, tuple[int, bytes | None]] = {}
            for ch in req["changes"]:
                cur = base.get(ch["path"])
                if cur is None or not cur.registered:
                    raise RpcError(
                        "not_registered", f"{ch['path']} is not registered", {"path": ch["path"]}
                    )
                if ch["expected_sha256"] != cur.sha256:
                    raise RpcError(
                        "path_conflict",
                        f"{ch['path']} changed on the server",
                        {"path": ch["path"], "current_sha256": cur.sha256},
                    )
                updates[ch["path"]] = (ch["sha256"], True)
                blobs[ch["sha256"]] = (ch["size"], ch["data"])
            return self._with_manifest(
                project["id"], self._commit_revision(project["id"], base, head, updates, blobs, req)
            )

        return self.mutate(req, digest, apply)

    def op_add(self, req: dict[str, Any], digest: str) -> dict[str, Any]:
        project = req["project"]

        def apply() -> dict[str, Any]:
            head = self._cas(project, req["expected_revision"])
            base = self._manifest(project["id"], head)
            updates: dict[str, tuple[str, bool]] = {}
            blobs: dict[str, tuple[int, bytes | None]] = {}
            for f in req["files"]:
                cur = base.get(f["path"])
                if cur is not None and cur.registered:
                    raise RpcError(
                        "already_registered",
                        f"{f['path']} is already registered",
                        {"path": f["path"]},
                    )
                updates[f["path"]] = (f["sha256"], True)
                blobs[f["sha256"]] = (f["size"], f["data"])
            result = self._commit_revision(project["id"], base, head, updates, blobs, req)
            return self._with_manifest(project["id"], result)

        return self.mutate(req, digest, apply)

    def op_remove(self, req: dict[str, Any], digest: str) -> dict[str, Any]:
        project = req["project"]

        def apply() -> dict[str, Any]:
            head = self._cas(project, req["expected_revision"])
            base = self._manifest(project["id"], head)
            updates: dict[str, tuple[str, bool]] = {}
            for p in req["paths"]:
                cur = base.get(p)
                if cur is None or not cur.registered:
                    raise RpcError("not_registered", f"{p} is not registered", {"path": p})
                updates[p] = (cur.sha256, False)
            result = self._commit_revision(project["id"], base, head, updates, {}, req)
            return self._with_manifest(project["id"], result)

        return self.mutate(req, digest, apply)

    def op_restore(self, req: dict[str, Any], digest: str) -> dict[str, Any]:
        project = req["project"]

        def apply() -> dict[str, Any]:
            head = self._cas(project, req["expected_revision"])
            base = self._manifest(project["id"], head)
            path, rev = req["path"], req["revision"]
            cur = base.get(path)
            if cur is None or not cur.registered:
                raise RpcError(
                    "not_registered",
                    f"{path} is not currently registered; re-register it with 'offgit add' first",
                    {"path": path},
                )
            if rev > head:
                raise RpcError("revision_not_found", f"revision {rev} does not exist")
            old = self._manifest(project["id"], rev).get(path)
            if old is None or not old.registered:
                raise RpcError("not_found", f"{path} was not registered at revision {rev}")
            if self._is_pruned(old.sha256):
                raise RpcError(
                    "blob_pruned",
                    f"{path} at revision {rev} was dropped by the large-file retention policy",
                    {"path": path, "revision": rev},
                )
            result = self._commit_revision(
                project["id"], base, head, {path: (old.sha256, True)}, {}, req
            )
            return self._with_manifest(project["id"], result)

        return self.mutate(req, digest, apply)

    def op_retention(self, req: dict[str, Any]) -> dict[str, Any]:
        """Query or set how many previous versions of large files a project keeps."""
        project = req["project"]
        new = req["keep_versions"]
        conn = self.conn
        with self.blob_lock():
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._require_project(project)
                old = self.retention_info(project)["keep_versions"]
                pruned = 0
                if new is not None and new != old:
                    if new > old:
                        large = conn.execute(
                            "SELECT COALESCE(SUM(b.size), 0) FROM projects p "
                            "JOIN revision_files rf ON rf.project_id=p.id "
                            "AND rf.revision=p.revision AND rf.registered=1 "
                            "JOIN blobs b ON b.sha256=rf.blob_sha256 "
                            "WHERE p.id=? AND b.size > ?",
                            (project["id"], sizes.LARGE_FILE_BYTES),
                        ).fetchone()[0]
                        self.blobs.require_space(
                            int(large) * (new - old), f"keeping {new} previous versions"
                        )
                    conn.execute(
                        "UPDATE projects SET large_keep_versions=? WHERE id=?",
                        (new, project["id"]),
                    )
                    pruned = self._mark_pruned()
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        if pruned:
            self.unlink_pruned()
        return {
            "keep_versions": old if new is None else new,
            "previous_keep_versions": old,
            "large_file_bytes": sizes.LARGE_FILE_BYTES,
            "pruned": pruned,
            "storage": self.storage(),
        }

    def op_settle(self, req: dict[str, Any]) -> dict[str, Any]:
        """Atomically learn the fate of an earlier request, or make sure it never commits."""
        conn = self.conn
        target = req["target_request_id"]
        conn.execute("BEGIN IMMEDIATE")
        try:
            if req["expected_server_epoch"] != self.server_epoch:
                raise RpcError(
                    "epoch_mismatch",
                    "server epoch changed; client must rebaseline",
                    {"server_epoch": self.server_epoch},
                )
            row = conn.execute(
                "SELECT request_digest, response_json, project_id FROM requests WHERE request_id=?",
                (target,),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO requests(request_id, project_id, operation, request_digest, "
                    "response_json, created_at) VALUES (?, ?, 'settle', ?, '{}', ?)",
                    (target, req["project"]["id"], ABANDONED, utcnow()),
                )
                conn.execute("COMMIT")
                return {"status": "abandoned"}
            digest, response_json, pid = row
            conn.execute("COMMIT")
            if pid != req["project"]["id"]:
                raise RpcError("not_found", "request belongs to a different project")
            if digest == ABANDONED:
                return {"status": "abandoned"}
            return {
                "status": "committed",
                "request_digest": digest,
                "response": json.loads(response_json),
            }
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


__all__ = ["Entry", "RpcError", "Store", "StoreError"]
