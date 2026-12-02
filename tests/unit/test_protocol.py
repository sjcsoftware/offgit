import uuid

import pytest

from offgit import sizes
from offgit.errors import ProtocolError
from offgit.hashing import sha256_hex
from offgit.identity import project_key
from offgit.protocol import (
    DEFAULT_LIMITS,
    HARD_LIMITS,
    MAX_MESSAGE_BYTES,
    canonical_digest,
    clamp_limits,
    decode_b64,
    encode_b64,
    loads_strict,
    validate_request,
)

CANON = "github.com/reflopai/reflop"
PROJECT = {"canonical_remote": CANON, "id": project_key(CANON)}


def req(op: str, **fields):  # type: ignore[no-untyped-def]
    return {"version": 2, "request_id": str(uuid.uuid4()), "operation": op, **fields}


def content(path: str, data: bytes, **extra):  # type: ignore[no-untyped-def]
    return {
        "path": path,
        "sha256": sha256_hex(data),
        "size": len(data),
        "data_b64": encode_b64(data),
        **extra,
    }


def test_duplicate_keys_rejected() -> None:
    with pytest.raises(ProtocolError):
        loads_strict(b'{"a": 1, "a": 2}')


def test_nan_rejected() -> None:
    with pytest.raises(ProtocolError):
        loads_strict(b'{"a": NaN}')


def test_size_cap() -> None:
    with pytest.raises(ProtocolError):
        loads_strict(b" " * 11, max_bytes=10)


def test_invalid_utf8() -> None:
    with pytest.raises(ProtocolError):
        loads_strict(b'{"a": "\xff"}')


@pytest.mark.parametrize("text", ["@@@@", "YWJ", "YWJj\n", "YW==Jj", "YWJj====", "Y"])
def test_malformed_base64(text: str) -> None:
    with pytest.raises(ProtocolError):
        decode_b64(text, max_bytes=100)


def test_noncanonical_base64() -> None:
    with pytest.raises(ProtocolError):
        decode_b64("YWJ=", max_bytes=100)  # trailing bits set
    assert decode_b64("YWJj", max_bytes=100) == b"abc"


def test_valid_push_request() -> None:
    r = req(
        "push",
        project=PROJECT,
        expected_server_epoch=str(uuid.uuid4()),
        expected_revision=2,
        changes=[content("PLAN.md", b"abc", expected_sha256=sha256_hex(b"old"))],
    )
    out = validate_request(r, DEFAULT_LIMITS)
    assert out["changes"][0]["data"] == b"abc"


def test_wrong_hash_rejected() -> None:
    c = content("PLAN.md", b"abc", expected_sha256=None)
    c["sha256"] = sha256_hex(b"abd")
    r = req(
        "push",
        project=PROJECT,
        expected_server_epoch=str(uuid.uuid4()),
        expected_revision=1,
        changes=[c],
    )
    with pytest.raises(ProtocolError) as ei:
        validate_request(r, DEFAULT_LIMITS)
    assert ei.value.code == "integrity_error"


def test_wrong_size_rejected() -> None:
    c = content("PLAN.md", b"abc", expected_sha256=None)
    c["size"] = 4
    r = req(
        "push",
        project=PROJECT,
        expected_server_epoch=str(uuid.uuid4()),
        expected_revision=1,
        changes=[c],
    )
    with pytest.raises(ProtocolError):
        validate_request(r, DEFAULT_LIMITS)


def test_oversize_file_rejected_before_decode() -> None:
    limits = dict(DEFAULT_LIMITS, max_file_bytes=4)
    c = content("A.md", b"12345")
    r = req("init", project=PROJECT, expected_server_epoch=str(uuid.uuid4()), files=[c])
    with pytest.raises(ProtocolError) as ei:
        validate_request(r, limits)
    assert ei.value.code == "limit_exceeded"


@pytest.mark.parametrize(
    "mutation",
    [
        lambda r: r.update(operation="exec"),
        lambda r: r.update(version=3),
        lambda r: r.update(version=True),
        lambda r: r.update(extra=1),
        lambda r: r.pop("project"),
        lambda r: r.update(request_id="not-a-uuid"),
        lambda r: r.update(request_id=str(uuid.uuid4()).upper()),
        lambda r: r["project"].update(id="0" * 64),
        lambda r: r["project"].update(canonical_remote="/etc/passwd"),
        lambda r: r.update(paths=["../etc/passwd"]),
        lambda r: r.update(paths=["a", "a"]),
        lambda r: r.update(expected_revision=-1),
        lambda r: r.update(expected_revision="1"),
    ],
)
def test_invalid_requests(mutation) -> None:  # type: ignore[no-untyped-def]
    r = req("fetch", project=dict(PROJECT), expected_revision=None, paths=None)
    mutation(r)
    with pytest.raises(ProtocolError):
        validate_request(r, DEFAULT_LIMITS)


def test_unsupported_version_code() -> None:
    r = req("hello")
    r["version"] = 99
    with pytest.raises(ProtocolError) as ei:
        validate_request(r, DEFAULT_LIMITS)
    assert ei.value.code == "unsupported_version"


def test_digest_ignores_request_id_only() -> None:
    a = req("hello")
    b = dict(a, request_id=str(uuid.uuid4()))
    assert canonical_digest(a) == canonical_digest(b)
    assert canonical_digest(a) != canonical_digest(dict(a, device="x"))


def test_limits_fit_message_cap() -> None:
    # inlined bytes (base64) plus a full manifest of generous entries fit the message cap
    b64 = (sizes.INLINE_BUDGET_BYTES + 2) // 3 * 4
    overhead = HARD_LIMITS["max_paths"] * 2048
    assert b64 + overhead < MAX_MESSAGE_BYTES
    assert clamp_limits({"max_paths": 10**9})["max_paths"] == HARD_LIMITS["max_paths"]


def test_v2_content_may_omit_inline_bytes_v1_may_not() -> None:
    c = content("big.bin", b"x" * 10)
    del c["data_b64"]
    r = req("init", project=PROJECT, expected_server_epoch=str(uuid.uuid4()), files=[c])
    out = validate_request(r, DEFAULT_LIMITS)
    assert out["files"][0]["data"] is None and out["files"][0]["size"] == 10
    with pytest.raises(ProtocolError):
        validate_request(dict(r, version=1), DEFAULT_LIMITS)


def test_v2_operations_unknown_to_v1() -> None:
    r = req("blob_status", blobs=[sha256_hex(b"a")])
    assert validate_request(r, DEFAULT_LIMITS)["blobs"] == [sha256_hex(b"a")]
    with pytest.raises(ProtocolError) as ei:
        validate_request(dict(r, version=1), DEFAULT_LIMITS)
    assert ei.value.code == "unknown_operation"
