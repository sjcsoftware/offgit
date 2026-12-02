"""Authoritative transactional store.

Every mutation: validate request -> ``BEGIN IMMEDIATE`` -> idempotency lookup ->
epoch + project + expected-revision (CAS) + per-path checks -> insert missing
blobs -> new immutable revision + full manifest -> move head -> record request
-> ``COMMIT``.  Any exception rolls the whole thing back.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from offgit import __version__
from offgit.paths import check_collisions
from offgit.server.schema import StoreError, open_store, utcnow
from offgit.server.settings import ServerSettings

REQUEST_RETENTION = 20_000  # most recent idempotency records kept (see docs/protocol.md)
ABANDONED = "abandoned"


class RpcError(Exception):
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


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

    def _blob(self, sha: str) -> bytes:
        row = self.conn.execute("SELECT size, data FROM blobs WHERE sha256=?", (sha,)).fetchone()
        if row is None:
            raise RpcError("integrity_error", "referenced blob is missing")
        size, data = row
        if len(data) != size or hashlib.sha256(data).hexdigest() != sha:
            raise RpcError("integrity_error", "stored blob failed verification")
        return bytes(data)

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
        from offgit.protocol import encode_b64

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
            contents = [
                {
                    "path": e.path,
                    "sha256": e.sha256,
                    "size": e.size,
                    "data_b64": encode_b64(self._blob(e.sha256)),
                }
                for e in wanted
            ]
            return {
                "revision": head,
                "manifest": [e.to_dict() for e in entries.values()],
                "contents": contents,
            }
        finally:
            self._end()

    def get_file(self, project: dict[str, str], revision: int, path: str) -> dict[str, Any]:
        from offgit.protocol import encode_b64

        self._begin_read()
        try:
            head = self._require_project(project)
            if revision > head:
                raise RpcError("revision_not_found", f"revision {revision} does not exist")
            entry = self._manifest(project["id"], revision).get(path)
            if entry is None:
                raise RpcError("not_found", f"{path} does not exist at revision {revision}")
            return {
                "revision": revision,
                "head_revision": head,
                "entry": entry.to_dict(),
                "data_b64": encode_b64(self._blob(entry.sha256)),
            }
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
                    "SELECT rf.path, rf.blob_sha256, b.size, rf.registered FROM revision_files rf "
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
                            {"path": p, "sha256": s, "size": z, "registered": bool(r)}
                            for p, s, z, r in changes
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
        row = self.conn.execute("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM blobs").fetchone()
        revs = self.conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0]
        projects = self.conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0]
        return {"blobs": row[0], "blob_bytes": row[1], "revisions": revs, "projects": projects}

    # -------------------------------------------------------------- mutations

    def mutate(
        self,
        req: dict[str, Any],
        digest: str,
        apply: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        """Run ``apply`` inside one IMMEDIATE transaction with idempotency bookkeeping."""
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
        blobs: dict[str, bytes],
        req: dict[str, Any],
    ) -> dict[str, Any]:
        """Write a new revision whose manifest is ``base`` with ``updates`` applied.

        ``updates`` maps path -> (sha256, registered).  Returns a result dict; if no
        effective change exists, no revision is created.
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
        sizes: dict[str, int] = {}
        for sha, data in blobs.items():
            sizes[sha] = len(data)
        for _p, (sha, reg, _c) in manifest.items():
            if reg and sha not in sizes:
                row = self.conn.execute("SELECT size FROM blobs WHERE sha256=?", (sha,)).fetchone()
                if row is None:
                    raise RpcError("integrity_error", "manifest references a missing blob")
                sizes[sha] = int(row[0])
        total = sum(sizes[v[0]] for v in manifest.values() if v[1])
        if total > limits["max_project_bytes"]:
            raise RpcError(
                "limit_exceeded",
                f"project would hold {total} bytes (limit {limits['max_project_bytes']})",
            )

        now = utcnow()
        for sha, data in blobs.items():
            self.conn.execute(
                "INSERT OR IGNORE INTO blobs(sha256, size, data, created_at) VALUES (?, ?, ?, ?)",
                (sha, len(data), sqlite3.Binary(data), now),
            )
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
        entries = self._manifest(pid, new_rev)
        return {
            "revision": new_rev,
            "previous_revision": head,
            "changed": changed,
            "manifest": [e.to_dict() for e in entries.values()],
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
        blobs = {f["sha256"]: f["data"] for f in files}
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
        for sha, data in blobs.items():
            self.conn.execute(
                "INSERT OR IGNORE INTO blobs(sha256, size, data, created_at) VALUES (?, ?, ?, ?)",
                (sha, len(data), sqlite3.Binary(data), now),
            )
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
        entries = self._manifest(pid, 1)
        return {
            "revision": 1,
            "previous_revision": 0,
            "changed": sorted(updates),
            "manifest": [e.to_dict() for e in entries.values()],
        }

    def op_push(self, req: dict[str, Any], digest: str) -> dict[str, Any]:
        project = req["project"]

        def apply() -> dict[str, Any]:
            head = self._cas(project, req["expected_revision"])
            base = self._manifest(project["id"], head)
            updates: dict[str, tuple[str, bool]] = {}
            blobs: dict[str, bytes] = {}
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
                blobs[ch["sha256"]] = ch["data"]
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
            blobs: dict[str, bytes] = {}
            for f in req["files"]:
                cur = base.get(f["path"])
                if cur is not None and cur.registered:
                    raise RpcError(
                        "already_registered",
                        f"{f['path']} is already registered",
                        {"path": f["path"]},
                    )
                updates[f["path"]] = (f["sha256"], True)
                blobs[f["sha256"]] = f["data"]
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
            result = self._commit_revision(
                project["id"], base, head, {path: (old.sha256, True)}, {}, req
            )
            return self._with_manifest(project["id"], result)

        return self.mutate(req, digest, apply)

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
