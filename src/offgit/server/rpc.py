"""RPC dispatcher: one bounded JSON request on stdin, one JSON response on stdout.

Launched by sshd as a forced command (``offgitd rpc``).  It takes no
arguments from the caller, never accepts paths/commands/credentials, and only
dispatches the allowlisted operations in :mod:`offgit.protocol`.

The streaming operations frame differently: ``blob_put`` is one JSON line
followed by the raw blob bytes (response: one JSON line); ``blob_get`` is one
JSON line answered by one JSON line followed by the raw bytes.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import traceback
from collections.abc import Callable
from typing import IO, Any

from offgit import __version__
from offgit.errors import ProtocolError
from offgit.protocol import (
    MAX_MESSAGE_BYTES,
    STREAM_OPERATIONS,
    SUPPORTED_VERSIONS,
    canonical_digest,
    dumps,
    error_response,
    loads_strict,
    ok_response,
    validate_request,
)
from offgit.server.errors import RpcError
from offgit.server.health import health_summary
from offgit.server.locks import LockBusy, flock
from offgit.server.schema import StoreError
from offgit.server.settings import ServerSettings, SettingsError, load_settings
from offgit.server.store import Store

StoreFactory = Callable[[ServerSettings], Store]


def _log(msg: str) -> None:
    # Diagnostics only: never file contents, never credentials.
    print(f"offgitd: {msg}", file=sys.stderr)


def dispatch(store: Store, req: dict[str, Any], digest: str) -> dict[str, Any]:
    op = req["operation"]
    settings = store.settings
    store.request_version = req["version"]
    if op == "hello":
        return {
            "protocol_versions": list(SUPPORTED_VERSIONS),
            "server_version": __version__,
            "limits": dict(settings.limits),
            "backup": health_summary(settings.health_path),
            "storage": store.storage(),
        }
    if op == "manifest":
        result = store.manifest(req["project"])
        result["limits"] = dict(settings.limits)
        result["backup"] = health_summary(settings.health_path)
        result["storage"] = store.storage()
        result["retention"] = store.retention_info(req["project"])
        return result
    if op == "blob_status":
        return store.blob_status(req["blobs"])
    if op == "retention":
        return store.op_retention(req)
    if op == "projects":
        return store.projects()
    if op == "fetch":
        return store.fetch(req["project"], req["expected_revision"], req["paths"])
    if op == "history":
        return store.history(req["project"], req["path"], req["limit"])
    if op == "get_file":
        return store.get_file(req["project"], req["revision"], req["path"])
    if op == "init":
        return store.op_init(req, digest)
    if op == "push":
        return store.op_push(req, digest)
    if op == "add":
        return store.op_add(req, digest)
    if op == "remove":
        return store.op_remove(req, digest)
    if op == "restore":
        return store.op_restore(req, digest)
    if op == "settle_request":
        return store.op_settle(req)
    raise RpcError("unknown_operation", f"unknown operation {op!r}")  # pragma: no cover


class _Ctx:
    """Envelope bits known so far, used to shape an error response."""

    def __init__(self) -> None:
        self.request_id: str | None = None
        self.server_block: dict[str, Any] | None = None
        self.version = 1

    def learn(self, doc: Any) -> None:
        if not isinstance(doc, dict):
            return
        rid = doc.get("request_id")
        if isinstance(rid, str) and len(rid) <= 64:
            self.request_id = rid
        v = doc.get("version")
        if isinstance(v, int) and not isinstance(v, bool) and v in SUPPORTED_VERSIONS:
            self.version = v

    def ok(self, result: dict[str, Any]) -> bytes:
        assert self.server_block is not None
        return dumps(ok_response(self.request_id, self.server_block, result, version=self.version))

    def error(self, exc: BaseException) -> bytes:
        code, message, details = _error_parts(exc)
        return dumps(
            error_response(
                self.request_id, self.server_block, code, message, details, version=self.version
            )
        )


def _error_parts(exc: BaseException) -> tuple[str, str, dict[str, Any] | None]:
    if isinstance(exc, RpcError):
        return exc.code, exc.message, exc.details
    if isinstance(exc, ProtocolError):
        return exc.code, exc.message, exc.details or None
    if isinstance(exc, StoreError):
        return exc.code, exc.message, None
    if isinstance(exc, LockBusy):
        return "server_busy", "server is in maintenance (restore/migration); retry later", None
    if isinstance(exc, sqlite3.OperationalError):
        busy = "locked" in str(exc) or "busy" in str(exc)
        if not busy:
            _log(f"database error: {exc}")
        if busy:
            return "server_busy", "database is busy; retry", None
        return "storage_error", "server storage error", None
    if isinstance(exc, (sqlite3.Error, OSError)):
        _log(f"storage error: {type(exc).__name__}: {exc}")
        return "storage_error", "server storage error", None
    # never leak tracebacks over the protocol
    _log(f"internal error: {type(exc).__name__}")
    if os.environ.get("OFFGIT_DEBUG"):
        traceback.print_exception(exc, file=sys.stderr)
    return "internal_error", "internal server error", None


def handle_request_bytes(
    raw: bytes,
    settings: ServerSettings,
    *,
    store_factory: StoreFactory | None = None,
) -> bytes:
    """Process one framed request and return the framed response bytes."""
    ctx = _Ctx()
    try:
        doc = loads_strict(raw, max_bytes=MAX_MESSAGE_BYTES)
        ctx.learn(doc)
        req = validate_request(doc, settings.limits)
        if req["operation"] in STREAM_OPERATIONS:
            raise ProtocolError("streaming operations need the streaming framing")
        digest = canonical_digest(doc)
        with flock(
            settings.locks_dir / "maintenance.lock",
            exclusive=False,
            timeout=settings.lock_timeout_seconds,
        ):
            store = (store_factory or Store)(settings)
            try:
                ctx.server_block = store.server_block()
                result = dispatch(store, req, digest)
            finally:
                store.close()
        return ctx.ok(result)
    except Exception as exc:
        return ctx.error(exc)


def _blob_put(store: Store, req: dict[str, Any], stdin: IO[bytes]) -> dict[str, Any]:
    blobs = store.blobs
    with store.blob_lock():
        needed = 0
        for b in req["blobs"]:
            if blobs.size_of(b["sha256"]) != b["size"]:
                needed += b["size"] - min(b["offset"], blobs.part_offset(b["sha256"]))
        blobs.require_space(needed)
        stored = []
        for b in req["blobs"]:
            outcome = blobs.receive(b["sha256"], b["size"], b["offset"], stdin)
            stored.append({"sha256": b["sha256"], "status": outcome})
    return {"stored": stored, "storage": store.storage()}


def _blob_get(
    store: Store, req: dict[str, Any]
) -> tuple[dict[str, Any], list[tuple[IO[bytes], int]]]:
    project = req["project"]
    store.request_version = req["version"]
    opened: list[tuple[IO[bytes], int]] = []
    out = []
    try:
        with store.blob_lock():
            store._begin_read()
            try:
                store._require_project(project)
                for b in req["blobs"]:
                    sha = b["sha256"]
                    ref = store.conn.execute(
                        "SELECT 1 FROM revision_files WHERE project_id=? AND blob_sha256=? LIMIT 1",
                        (project["id"], sha),
                    ).fetchone()
                    row = store._blob_row(sha)
                    if ref is None or row is None:
                        raise RpcError("not_found", "content is not part of this project")
                    if row[1] is not None:
                        raise RpcError(
                            "blob_pruned", "this old version was dropped by the retention policy"
                        )
                    size = row[0]
                    if b["offset"] > size:
                        raise ProtocolError("offset beyond the blob size")
                    try:
                        fh = store.blobs.open(sha)
                    except FileNotFoundError as exc:
                        raise RpcError("integrity_error", "stored blob file is missing") from exc
                    opened.append((fh, size - b["offset"]))
                    if os.fstat(fh.fileno()).st_size != size:
                        raise RpcError("integrity_error", "stored blob file has the wrong size")
                    fh.seek(b["offset"])
                    out.append(
                        {
                            "sha256": sha,
                            "size": size,
                            "offset": b["offset"],
                            "length": size - b["offset"],
                        }
                    )
            finally:
                store._end()
    except BaseException:
        for fh, _n in opened:
            fh.close()
        raise
    return {"blobs": out}, opened


def handle_stream(
    req: dict[str, Any],
    ctx: _Ctx,
    stdin: IO[bytes],
    stdout: IO[bytes],
    settings: ServerSettings,
    store_factory: StoreFactory | None = None,
) -> int:
    opened: list[tuple[IO[bytes], int]] = []
    try:
        with flock(
            settings.locks_dir / "maintenance.lock",
            exclusive=False,
            timeout=settings.lock_timeout_seconds,
        ):
            store = (store_factory or Store)(settings)
            try:
                ctx.server_block = store.server_block()
                if req["operation"] == "blob_put":
                    result = _blob_put(store, req, stdin)
                else:
                    result, opened = _blob_get(store, req)
            finally:
                store.close()
    except Exception as exc:
        stdout.write(ctx.error(exc))
        stdout.flush()
        return 1
    stdout.write(ctx.ok(result))
    try:
        for fh, length in opened:
            left = length
            while left:
                chunk = fh.read(min(1 << 20, left))
                if not chunk:
                    _log("blob file shrank while streaming")
                    return 1
                stdout.write(chunk)
                left -= len(chunk)
        stdout.flush()
    finally:
        for fh, _n in opened:
            fh.close()
    return 0


_STREAM_HEADER_MAX = 8 * 1024 * 1024


def serve_io(
    stdin: IO[bytes],
    stdout: IO[bytes],
    settings: ServerSettings,
    *,
    store_factory: StoreFactory | None = None,
) -> int:
    """Serve one request read from ``stdin`` (either framing)."""
    try:
        header = stdin.readline(MAX_MESSAGE_BYTES + 1)
        if len(header) > MAX_MESSAGE_BYTES:
            raise ProtocolError("request exceeds size limit", code="message_too_large")
    except ProtocolError as exc:
        stdout.write(dumps(error_response(None, None, exc.code, exc.message, version=1)))
        stdout.flush()
        return 1
    if header.endswith(b"\n") and len(header) <= _STREAM_HEADER_MAX:
        ctx = _Ctx()
        try:
            doc = loads_strict(header, max_bytes=_STREAM_HEADER_MAX)
        except ProtocolError:
            doc = None
        if isinstance(doc, dict) and doc.get("operation") in STREAM_OPERATIONS:
            ctx.learn(doc)
            try:
                req = validate_request(doc, settings.limits)
            except ProtocolError as exc:
                stdout.write(ctx.error(exc))
                stdout.flush()
                return 1
            return handle_stream(req, ctx, stdin, stdout, settings, store_factory)
    try:
        rest = read_bounded(stdin, MAX_MESSAGE_BYTES - len(header))
    except ProtocolError as exc:
        stdout.write(dumps(error_response(None, None, exc.code, exc.message, version=1)))
        stdout.flush()
        return 1
    stdout.write(handle_request_bytes(header + rest, settings, store_factory=store_factory))
    stdout.flush()
    return 0


def read_bounded(stream: IO[bytes], limit: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(min(1 << 20, limit + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > limit:
            raise ProtocolError("request exceeds size limit", code="message_too_large")
    return b"".join(chunks)


def serve(stdin: IO[bytes] | None = None, stdout: IO[bytes] | None = None) -> int:
    os.umask(0o077)
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout.buffer
    try:
        settings = load_settings()
    except SettingsError as exc:
        _log(f"configuration error: {exc}")
        stdout.write(
            dumps(
                error_response(
                    None, None, "server_misconfigured", "server misconfigured", version=1
                )
            )
        )
        stdout.flush()
        return 1
    return serve_io(stdin, stdout, settings)
