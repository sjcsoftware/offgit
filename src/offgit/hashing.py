"""Content hashing. offgit hashes exact bytes with SHA-256 (no newline/encoding normalization)."""

from __future__ import annotations

import hashlib
import re

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_sha256(value: object) -> bool:
    return isinstance(value, str) and bool(SHA256_RE.match(value))


def short(digest: str | None, n: int = 12) -> str:
    if not digest:
        return "-"
    return digest[:n] + "…"
