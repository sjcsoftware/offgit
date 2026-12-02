"""RPC dispatcher: one bounded JSON request on stdin, one JSON response on stdout.

Launched by sshd as a forced command (``offgit-server rpc``).  It takes no
arguments from the caller, never accepts paths/commands/credentials, and only
dispatches the allowlisted operations in :mod:`offgit.protocol`.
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
    SUPPORTED_VERSIONS,
    canonical_digest,
    dumps,
    error_response,
    loads_strict,
    ok_response,
    validate_request,
)
from offgit.server.health import health_summary
from offgit.server.locks import LockBusy, flock
from offgit.server.schema import StoreError
from offgit.server.settings import ServerSettings, SettingsError, load_settings
from offgit.server.store import RpcError, Store

StoreFactory = Callable[[ServerSettings], Store]


def _log(msg: str) -> None:
    # Diagnostics only: never file contents, never credentials.
    print(f"offgit-server: {msg}", file=sys.stderr)


def dispatch(store: Store, req: dict[str, Any], digest: str) -> dict[str, Any]:
    op = req["operation"]
    settings = store.settings
    if op == "hello":
        return {
            "protocol_versions": list(SUPPORTED_VERSIONS),
            "server_version": __version__,
            "limits": dict(settings.limits),
            "backup": health_summary(settings.health_path),
        }
    if op == "manifest":
        result = store.manifest(req["project"])
        result["limits"] = dict(settings.limits)
        result["backup"] = health_summary(settings.health_path)
        return result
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


def handle_request_bytes(
    raw: bytes,
    settings: ServerSettings,
    *,
    store_factory: StoreFactory | None = None,
) -> bytes:
    """Process one framed request and return the framed response bytes."""
    request_id: str | None = None
    server_block: dict[str, Any] | None = None
    try:
        doc = loads_strict(raw, max_bytes=MAX_MESSAGE_BYTES)
        if isinstance(doc, dict) and isinstance(doc.get("request_id"), str):
            rid = doc["request_id"]
            request_id = rid if len(rid) <= 64 else None
        req = validate_request(doc, settings.limits)
        digest = canonical_digest(doc)
        with flock(
            settings.locks_dir / "maintenance.lock",
            exclusive=False,
            timeout=settings.lock_timeout_seconds,
        ):
            store = (store_factory or Store)(settings)
            try:
                server_block = store.server_block()
                result = dispatch(store, req, digest)
            finally:
                store.close()
        return dumps(ok_response(request_id, server_block, result))
    except RpcError as exc:
        return dumps(error_response(request_id, server_block, exc.code, exc.message, exc.details))
    except ProtocolError as exc:
        return dumps(
            error_response(request_id, server_block, exc.code, exc.message, exc.details or None)
        )
    except StoreError as exc:
        return dumps(error_response(request_id, server_block, exc.code, exc.message))
    except LockBusy:
        return dumps(
            error_response(
                request_id,
                server_block,
                "server_busy",
                "server is in maintenance (restore/migration); retry later",
            )
        )
    except sqlite3.OperationalError as exc:
        busy = "locked" in str(exc) or "busy" in str(exc)
        if not busy:
            _log(f"database error: {exc}")
        return dumps(
            error_response(
                request_id,
                server_block,
                "server_busy" if busy else "storage_error",
                "database is busy; retry" if busy else "server storage error",
            )
        )
    except (sqlite3.Error, OSError) as exc:
        _log(f"storage error: {type(exc).__name__}: {exc}")
        return dumps(
            error_response(request_id, server_block, "storage_error", "server storage error")
        )
    except Exception as exc:  # never leak tracebacks over the protocol
        _log(f"internal error: {type(exc).__name__}")
        if os.environ.get("OFFGIT_DEBUG"):
            traceback.print_exc(file=sys.stderr)
        return dumps(
            error_response(request_id, server_block, "internal_error", "internal server error")
        )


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
            dumps(error_response(None, None, "server_misconfigured", "server misconfigured"))
        )
        stdout.flush()
        return 1
    try:
        raw = read_bounded(stdin, MAX_MESSAGE_BYTES)
    except ProtocolError as exc:
        stdout.write(dumps(error_response(None, None, exc.code, exc.message)))
        stdout.flush()
        return 1
    stdout.write(handle_request_bytes(raw, settings))
    stdout.flush()
    return 0
