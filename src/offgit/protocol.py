"""offgit RPC protocol v2 (shared by client and server; the server also speaks v1).

One UTF-8 JSON request document on stdin, one UTF-8 JSON response document on
stdout.  Documents are bounded, duplicate keys and non-finite numbers are
rejected, unexpected fields are rejected, small file bytes travel inline as
strict base64 with SHA-256 + size verification.  The two streaming operations
(``blob_put``/``blob_get``) send one JSON line followed by raw bytes.  See
docs/protocol.md.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import uuid
from collections.abc import Callable
from typing import Any

from offgit.errors import ProtocolError
from offgit.hashing import is_sha256, sha256_hex
from offgit.identity import project_key, validate_canonical
from offgit.paths import validate_rel_path

PROTOCOL_VERSION = 2
SUPPORTED_VERSIONS = (1, 2)

MIB = 1024 * 1024
MAX_MESSAGE_BYTES = 64 * MIB  # encoded JSON request/response cap (fixed)
MAX_STDERR_BYTES = 64 * 1024
# v1 clients receive every file inline, so they only get what fits the old ceilings.
V1_MAX_FILE_BYTES = 16 * MIB
V1_MAX_INLINE_BYTES = 40 * MIB
# File bytes travel as streams, so sizes are effectively unlimited (bounded by disk space,
# which is checked before anything is uploaded).  The path count stays bounded because a
# whole manifest still travels in one JSON message.
UNLIMITED_BYTES = 2**50
DEFAULT_LIMITS: dict[str, int] = {
    "max_file_bytes": UNLIMITED_BYTES,
    "max_project_bytes": UNLIMITED_BYTES,
    "max_paths": 10_000,
}
HARD_LIMITS: dict[str, int] = dict(DEFAULT_LIMITS)
MAX_HISTORY_LIMIT = 1000
MAX_DEVICE_LEN = 64
MAX_BLOBS_PER_REQUEST = 20_000
MAX_KEEP_VERSIONS = 1000

MUTATING_OPERATIONS = frozenset(
    {"init", "push", "add", "remove", "restore", "settle_request", "retention"}
)
READ_OPERATIONS = frozenset(
    {"hello", "manifest", "projects", "fetch", "history", "get_file", "blob_status"}
)
STREAM_OPERATIONS = frozenset({"blob_put", "blob_get"})
OPERATIONS = MUTATING_OPERATIONS | READ_OPERATIONS | STREAM_OPERATIONS
V2_OPERATIONS = frozenset({"blob_status", "retention"}) | STREAM_OPERATIONS


def clamp_limits(limits: dict[str, int]) -> dict[str, int]:
    out = dict(DEFAULT_LIMITS)
    for key, val in limits.items():
        if key not in HARD_LIMITS:
            raise ValueError(f"unknown limit {key!r}")
        if isinstance(val, bool) or not isinstance(val, int) or val < 1:
            raise ValueError(f"invalid limit {key}={val!r}")
        out[key] = min(val, HARD_LIMITS[key])
    return out


# ---------------------------------------------------------------------------
# JSON encoding / decoding


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise ProtocolError(f"duplicate JSON key {key!r}", code="invalid_request")
        out[key] = val
    return out


def _reject_constant(name: str) -> Any:
    raise ProtocolError(f"non-finite number {name} not allowed", code="invalid_request")


def loads_strict(data: bytes, *, max_bytes: int = MAX_MESSAGE_BYTES) -> Any:
    if len(data) > max_bytes:
        raise ProtocolError("message exceeds size limit", code="message_too_large")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProtocolError("message is not valid UTF-8", code="invalid_request") from exc
    try:
        return json.loads(
            text, object_pairs_hook=_reject_duplicates, parse_constant=_reject_constant
        )
    except ProtocolError:
        raise
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ProtocolError(f"malformed JSON: {exc}", code="invalid_request") from exc


def dumps(doc: Any) -> bytes:
    return (
        json.dumps(doc, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
    ).encode("utf-8")


def canonical_digest(doc: dict[str, Any]) -> str:
    """Digest of a request for idempotency: everything except the request id."""
    body = {k: v for k, v in doc.items() if k != "request_id"}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


def encode_b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


_B64_RE = re.compile(r"^[A-Za-z0-9+/]*={0,2}$")


def decode_b64(text: str, *, max_bytes: int) -> bytes:
    if not isinstance(text, str) or len(text) % 4 or not _B64_RE.match(text):
        raise ProtocolError("malformed base64", code="invalid_request")
    if len(text) // 4 * 3 > max_bytes + 3:
        raise ProtocolError("encoded content exceeds the per-file limit", code="limit_exceeded")
    try:
        data = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ProtocolError("malformed base64", code="invalid_request") from exc
    if encode_b64(data) != text:
        raise ProtocolError("non-canonical base64", code="invalid_request")
    return data


# ---------------------------------------------------------------------------
# Field validators


Validator = Callable[[Any, str], Any]


def _bad(where: str, what: str) -> ProtocolError:
    return ProtocolError(f"{where}: {what}", code="invalid_request")


def v_uuid(val: Any, where: str) -> str:
    if not isinstance(val, str):
        raise _bad(where, "expected UUID string")
    try:
        parsed = uuid.UUID(val)
    except ValueError as exc:
        raise _bad(where, "expected UUID string") from exc
    if str(parsed) != val:
        raise _bad(where, "UUID must be lower-case canonical form")
    return val


def v_sha(val: Any, where: str) -> str:
    if not is_sha256(val):
        raise _bad(where, "expected lower-case hex SHA-256")
    return str(val)


def v_opt_sha(val: Any, where: str) -> str | None:
    return None if val is None else v_sha(val, where)


def v_nonneg(val: Any, where: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 0 or val > 2**62:
        raise _bad(where, "expected non-negative integer")
    return val


def v_pos(val: Any, where: str) -> int:
    v = v_nonneg(val, where)
    if v < 1:
        raise _bad(where, "expected positive integer")
    return v


def v_opt_nonneg(val: Any, where: str) -> int | None:
    return None if val is None else v_nonneg(val, where)


def v_bool(val: Any, where: str) -> bool:
    if not isinstance(val, bool):
        raise _bad(where, "expected boolean")
    return val


def v_path(val: Any, where: str) -> str:
    if not isinstance(val, str):
        raise _bad(where, "expected path string")
    try:
        return validate_rel_path(val)
    except Exception as exc:
        raise ProtocolError(f"{where}: invalid path", code="invalid_path") from exc


def v_opt_path(val: Any, where: str) -> str | None:
    return None if val is None else v_path(val, where)


def v_device(val: Any, where: str) -> str | None:
    if val is None:
        return None
    if not isinstance(val, str) or not re.match(r"^[A-Za-z0-9._-]{1,64}$", val):
        raise _bad(where, "invalid device label")
    return val


def v_project(val: Any, where: str) -> dict[str, str]:
    obj = _object(val, where, {"canonical_remote": None, "id": None})
    canonical = obj["canonical_remote"]
    if not isinstance(canonical, str):
        raise _bad(where, "canonical_remote must be a string")
    try:
        validate_canonical(canonical)
    except Exception as exc:
        raise ProtocolError(f"{where}: invalid canonical identity", code="invalid_project") from exc
    pid = v_sha(obj["id"], f"{where}.id")
    if project_key(canonical) != pid:
        raise ProtocolError(f"{where}: project id does not match identity", code="invalid_project")
    return {"canonical_remote": canonical, "id": pid}


def _object(val: Any, where: str, fields: dict[str, Any], optional: set[str] | None = None) -> dict:
    if not isinstance(val, dict):
        raise _bad(where, "expected object")
    optional = optional or set()
    unknown = set(val) - set(fields)
    if unknown:
        raise _bad(where, f"unexpected fields {sorted(unknown)}")
    missing = set(fields) - set(val) - optional
    if missing:
        raise _bad(where, f"missing fields {sorted(missing)}")
    return val


def _list(val: Any, where: str, max_items: int) -> list[Any]:
    if not isinstance(val, list):
        raise _bad(where, "expected list")
    if len(val) > max_items:
        raise ProtocolError(f"{where}: too many items", code="limit_exceeded")
    return val


def decode_content(
    item: Any, where: str, limits: dict[str, int], *, with_expected: bool, inline_optional: bool
) -> dict:
    """Validate a ``{path, sha256, size[, data_b64][, expected_sha256]}`` object and decode it.

    Without ``data_b64`` (v2 only) the bytes must already be on the server (``blob_put``);
    ``data`` is then ``None``.
    """
    fields = {"path": None, "sha256": None, "size": None, "data_b64": None}
    if with_expected:
        fields["expected_sha256"] = None
    obj = _object(item, where, fields, {"data_b64"} if inline_optional else None)
    path = v_path(obj["path"], f"{where}.path")
    digest = v_sha(obj["sha256"], f"{where}.sha256")
    size = v_nonneg(obj["size"], f"{where}.size")
    if size > limits["max_file_bytes"]:
        raise ProtocolError(f"{where}: {path} exceeds the per-file limit", code="limit_exceeded")
    out: dict[str, Any] = {"path": path, "sha256": digest, "size": size, "data": None}
    if with_expected:
        out["expected_sha256"] = v_opt_sha(obj["expected_sha256"], f"{where}.expected_sha256")
    if "data_b64" not in obj:
        return out
    data = decode_b64(obj["data_b64"], max_bytes=min(limits["max_file_bytes"], MAX_MESSAGE_BYTES))
    if len(data) != size:
        raise ProtocolError(f"{where}: {path} size mismatch", code="integrity_error")
    if sha256_hex(data) != digest:
        raise ProtocolError(f"{where}: {path} hash mismatch", code="integrity_error")
    out["data"] = data
    return out


def v_keep_versions(val: Any, where: str) -> int | None:
    if val is None:
        return None
    v = v_nonneg(val, where)
    if v > MAX_KEEP_VERSIONS:
        raise _bad(where, f"at most {MAX_KEEP_VERSIONS}")
    return v


def _blob_list(val: Any, where: str, fields: dict[str, Any]) -> list[dict[str, Any]]:
    items = _list(val, where, MAX_BLOBS_PER_REQUEST)
    out: list[dict[str, Any]] = []
    for i, it in enumerate(items):
        w = f"{where}[{i}]"
        obj = _object(it, w, fields)
        out.append({k: (v_sha if k == "sha256" else v_nonneg)(obj[k], f"{w}.{k}") for k in fields})
    if len({b["sha256"] for b in out}) != len(out):
        raise _bad(where, "duplicate blobs")
    return out


def v_blob_shas(val: Any, where: str) -> list[str]:
    items = _list(val, where, MAX_BLOBS_PER_REQUEST)
    out = [v_sha(s, f"{where}[{i}]") for i, s in enumerate(items)]
    if len(set(out)) != len(out):
        raise _bad(where, "duplicate blobs")
    return out


def v_blob_puts(val: Any, where: str) -> list[dict[str, Any]]:
    out = _blob_list(val, where, {"sha256": None, "size": None, "offset": None})
    for b in out:
        if b["offset"] > b["size"]:
            raise _bad(where, "offset beyond size")
    return out


def v_blob_gets(val: Any, where: str) -> list[dict[str, Any]]:
    return _blob_list(val, where, {"sha256": None, "offset": None})


def _paths_unique(paths: list[str], where: str) -> None:
    if len(set(paths)) != len(paths):
        raise _bad(where, "duplicate paths")


# ---------------------------------------------------------------------------
# Request validation (server side; the client constructs the same shapes)

_ENVELOPE = {"version", "request_id", "operation", "device", "client_version"}
_MUTATION_BASE = {"project": v_project, "expected_server_epoch": v_uuid}

_OP_FIELDS: dict[str, dict[str, Validator]] = {
    "hello": {},
    "projects": {},
    "manifest": {"project": v_project},
    "fetch": {"project": v_project, "expected_revision": v_opt_nonneg, "paths": lambda v, w: v},
    "history": {"project": v_project, "path": v_opt_path, "limit": v_pos},
    "get_file": {"project": v_project, "revision": v_pos, "path": v_path},
    "init": {**_MUTATION_BASE, "files": lambda v, w: v},
    "push": {**_MUTATION_BASE, "expected_revision": v_nonneg, "changes": lambda v, w: v},
    "add": {**_MUTATION_BASE, "expected_revision": v_nonneg, "files": lambda v, w: v},
    "remove": {**_MUTATION_BASE, "expected_revision": v_nonneg, "paths": lambda v, w: v},
    "restore": {
        **_MUTATION_BASE,
        "expected_revision": v_nonneg,
        "path": v_path,
        "revision": v_pos,
    },
    "settle_request": {**_MUTATION_BASE, "target_request_id": v_uuid},
    "retention": {"project": v_project, "keep_versions": v_keep_versions},
    "blob_status": {"blobs": v_blob_shas},
    "blob_put": {"blobs": v_blob_puts},
    "blob_get": {"project": v_project, "blobs": v_blob_gets},
}


def validate_request(doc: Any, limits: dict[str, int]) -> dict[str, Any]:
    """Validate an untrusted request document; returns a normalized request dict.

    Content items are decoded and verified (``data`` holds bytes).
    """
    if not isinstance(doc, dict):
        raise _bad("request", "expected JSON object")
    version = doc.get("version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise _bad("request.version", "expected integer")
    if version not in SUPPORTED_VERSIONS:
        raise ProtocolError(
            f"unsupported protocol version {version}",
            code="unsupported_version",
            details={"supported": list(SUPPORTED_VERSIONS)},
        )
    op = doc.get("operation")
    if op not in OPERATIONS or (op in V2_OPERATIONS and version < 2):
        raise ProtocolError(f"unknown operation {op!r}", code="unknown_operation")
    spec = _OP_FIELDS[op]
    allowed = _ENVELOPE | set(spec)
    unknown = set(doc) - allowed
    if unknown:
        raise _bad("request", f"unexpected fields {sorted(unknown)}")
    missing = ({"version", "request_id", "operation"} | set(spec)) - set(doc)
    if missing:
        raise _bad("request", f"missing fields {sorted(missing)}")
    out: dict[str, Any] = {
        "version": version,
        "request_id": v_uuid(doc["request_id"], "request.request_id"),
        "operation": op,
        "device": v_device(doc.get("device"), "request.device"),
    }
    cv = doc.get("client_version")
    if cv is not None and (not isinstance(cv, str) or len(cv) > 64):
        raise _bad("request.client_version", "invalid")
    for name, validator in spec.items():
        out[name] = validator(doc[name], f"request.{name}")

    max_paths = limits["max_paths"]
    if op in ("init", "add"):
        items = _list(doc["files"], "request.files", max_paths)
        if not items:
            raise _bad("request.files", "at least one file is required")
        out["files"] = [
            decode_content(
                it, f"request.files[{i}]", limits, with_expected=False, inline_optional=version >= 2
            )
            for i, it in enumerate(items)
        ]
        _paths_unique([f["path"] for f in out["files"]], "request.files")
    elif op == "push":
        items = _list(doc["changes"], "request.changes", max_paths)
        if not items:
            raise _bad("request.changes", "at least one change is required")
        out["changes"] = [
            decode_content(
                it,
                f"request.changes[{i}]",
                limits,
                with_expected=True,
                inline_optional=version >= 2,
            )
            for i, it in enumerate(items)
        ]
        _paths_unique([c["path"] for c in out["changes"]], "request.changes")
    elif op == "remove":
        items = _list(doc["paths"], "request.paths", max_paths)
        if not items:
            raise _bad("request.paths", "at least one path is required")
        out["paths"] = [v_path(p, f"request.paths[{i}]") for i, p in enumerate(items)]
        _paths_unique(out["paths"], "request.paths")
    elif op == "fetch":
        if doc["paths"] is None:
            out["paths"] = None
        else:
            items = _list(doc["paths"], "request.paths", max_paths)
            out["paths"] = [v_path(p, f"request.paths[{i}]") for i, p in enumerate(items)]
            _paths_unique(out["paths"], "request.paths")
    elif op == "history" and out["limit"] > MAX_HISTORY_LIMIT:
        raise ProtocolError("history limit too large", code="limit_exceeded")
    return out


# ---------------------------------------------------------------------------
# Response helpers


def ok_response(
    request_id: str | None,
    server: dict[str, Any],
    result: Any,
    *,
    version: int = PROTOCOL_VERSION,
) -> dict[str, Any]:
    return {
        "version": version,
        "request_id": request_id,
        "ok": True,
        "server": server,
        "result": result,
    }


def error_response(
    request_id: str | None,
    server: dict[str, Any] | None,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
    *,
    version: int = PROTOCOL_VERSION,
) -> dict[str, Any]:
    return {
        "version": version,
        "request_id": request_id,
        "ok": False,
        "server": server,
        "error": {"code": code, "message": message, "details": details or {}},
    }


def validate_manifest_entries(
    entries: Any, limits: dict[str, int], where: str
) -> list[dict[str, Any]]:
    """Client-side validation of a manifest list returned by the server."""
    items = _list(entries, where, HARD_LIMITS["max_paths"] * 4)
    out: list[dict[str, Any]] = []
    for i, it in enumerate(items):
        w = f"{where}[{i}]"
        obj = _object(
            it,
            w,
            {
                "path": None,
                "sha256": None,
                "size": None,
                "registered": None,
                "changed_revision": None,
                "changed_at": None,
            },
        )
        out.append(
            {
                "path": v_path(obj["path"], f"{w}.path"),
                "sha256": v_sha(obj["sha256"], f"{w}.sha256"),
                "size": v_nonneg(obj["size"], f"{w}.size"),
                "registered": v_bool(obj["registered"], f"{w}.registered"),
                "changed_revision": v_nonneg(obj["changed_revision"], f"{w}.changed_revision"),
                "changed_at": obj["changed_at"] if isinstance(obj["changed_at"], str) else None,
            }
        )
    _paths_unique([e["path"] for e in out], where)
    return out


def validate_server_block(val: Any) -> dict[str, Any]:
    obj = _object(val, "response.server", {"id": None, "epoch": None, "version": None})
    v_uuid(obj["id"], "response.server.id")
    v_uuid(obj["epoch"], "response.server.epoch")
    if not isinstance(obj["version"], str):
        raise ProtocolError("response.server.version: expected string")
    return obj


def validate_response_envelope(doc: Any, request_id: str) -> dict[str, Any]:
    if not isinstance(doc, dict):
        raise ProtocolError("response is not a JSON object")
    ok = doc.get("ok")
    expected = {"version", "request_id", "ok", "server", "result" if ok is True else "error"}
    if set(doc) != expected:
        raise ProtocolError("response has unexpected shape")
    # An older server rejects our version with a v1 error document; let it through so the
    # caller can show the real reason (unsupported_version).
    if doc["version"] != PROTOCOL_VERSION and not (ok is False and doc["version"] == 1):
        raise ProtocolError(f"server answered with protocol version {doc['version']!r}")
    if doc["request_id"] not in (request_id, None):
        raise ProtocolError("response request_id does not match request")
    if ok is True:
        validate_server_block(doc["server"])
        if not isinstance(doc["result"], dict):
            raise ProtocolError("response result must be an object")
    else:
        if doc["server"] is not None:
            validate_server_block(doc["server"])
        err = doc["error"]
        if not isinstance(err, dict) or not isinstance(err.get("code"), str):
            raise ProtocolError("malformed error response")
    return doc
