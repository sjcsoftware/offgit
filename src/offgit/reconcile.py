"""Three-way reconciliation planner (pure functions, no I/O).

B = last verified common base in this worktree (or unknown),
L = current local hash (or missing), R = authoritative server hash (or unregistered).

| Condition                 | push            | pull             | sync     | status       |
|---------------------------|-----------------|------------------|----------|--------------|
| L = R                     | no-op, base:=R  | no-op, base:=R   | no-op    | in sync      |
| L != B, R = B             | upload L        | keep, report     | upload   | local ahead  |
| L = B, R != B             | keep, report    | download R       | download | remote ahead |
| L != B, R != B, L != R    | conflict        | conflict         | conflict | conflict     |

Unknown B: L missing -> download on pull/sync; L = R -> adopt; L != R -> conflict.
Missing L is never a deletion.  Mtimes are never consulted.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from offgit.local_state import FileBase


class Kind(StrEnum):
    IN_SYNC = "in_sync"
    LOCAL_AHEAD = "local_ahead"
    REMOTE_AHEAD = "remote_ahead"
    CONFLICT = "conflict"
    MISSING = "missing"  # registered on server, absent locally
    UNREGISTERED = "unregistered"  # removed on server; local untouched
    UNREGISTERED_MODIFIED = "unregistered_modified"
    UNSAFE = "unsafe"


@dataclass
class Observation:
    path: str
    exists: bool
    sha256: str | None = None
    size: int | None = None
    data: bytes | None = None
    unsafe: str | None = None


@dataclass
class Remote:
    path: str
    sha256: str
    size: int
    registered: bool
    changed_revision: int = 0

    @classmethod
    def from_entry(cls, e: dict[str, Any]) -> Remote:
        return cls(e["path"], e["sha256"], e["size"], e["registered"], e.get("changed_revision", 0))


@dataclass
class FileStatus:
    path: str
    kind: Kind
    base: str | None
    local: str | None
    remote: str | None
    local_exists: bool
    remote_size: int | None = None
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "state": self.kind.value,
            "base_sha256": self.base,
            "local_sha256": self.local,
            "remote_sha256": self.remote,
            "local_exists": self.local_exists,
            "remote_size": self.remote_size,
            "detail": self.detail,
        }


def classify(
    path: str, base: FileBase | None, local: Observation, remote: Remote | None
) -> FileStatus:
    b = base.base_sha256 if base is not None else None
    lh = local.sha256 if local.exists else None
    if remote is None or not remote.registered:
        if local.unsafe is None and local.exists and b is not None and lh != b:
            kind = Kind.UNREGISTERED_MODIFIED
        else:
            kind = Kind.UNREGISTERED
        return FileStatus(path, kind, b, lh, None, local.exists)
    r = remote.sha256
    fs = FileStatus(path, Kind.IN_SYNC, b, lh, r, local.exists, remote.size)
    if local.unsafe is not None:
        fs.kind, fs.detail = Kind.UNSAFE, local.unsafe
        return fs
    if not local.exists:
        fs.kind = Kind.MISSING
        return fs
    if lh == r:
        fs.kind = Kind.IN_SYNC
    elif b is None:
        fs.kind = Kind.CONFLICT
        fs.detail = "no common base: local file differs from the server copy"
    elif lh != b and r == b:
        fs.kind = Kind.LOCAL_AHEAD
    elif lh == b and r != b:
        fs.kind = Kind.REMOTE_AHEAD
    else:
        fs.kind = Kind.CONFLICT
        fs.detail = "changed locally and on the server"
    return fs


@dataclass
class Plan:
    statuses: list[FileStatus]
    uploads: list[FileStatus] = field(default_factory=list)
    downloads: list[FileStatus] = field(default_factory=list)
    adopt: list[FileStatus] = field(default_factory=list)  # L == R, base update only
    skipped: list[FileStatus] = field(default_factory=list)  # opposite direction / missing
    conflicts: list[FileStatus] = field(default_factory=list)
    unsafe: list[FileStatus] = field(default_factory=list)
    unregistered: list[FileStatus] = field(default_factory=list)
    forced: list[FileStatus] = field(default_factory=list)  # explicit resolutions

    @property
    def blocked(self) -> bool:
        return bool(self.conflicts or self.unsafe)


def make_plan(
    statuses: list[FileStatus],
    *,
    direction: str,
    prefer_local: set[str] | None = None,
    prefer_remote: set[str] | None = None,
) -> Plan:
    """Build an operation plan. ``direction`` is ``push``, ``pull`` or ``sync``."""
    prefer_local = prefer_local or set()
    prefer_remote = prefer_remote or set()
    up = direction in ("push", "sync")
    down = direction in ("pull", "sync")
    plan = Plan(statuses=statuses)
    for s in statuses:
        if s.kind is Kind.IN_SYNC:
            if s.base != s.remote:
                plan.adopt.append(s)
        elif s.kind is Kind.LOCAL_AHEAD:
            (plan.uploads if up else plan.skipped).append(s)
        elif s.kind is Kind.REMOTE_AHEAD or s.kind is Kind.MISSING:
            (plan.downloads if down else plan.skipped).append(s)
        elif s.kind is Kind.CONFLICT:
            if s.path in prefer_local and up:
                plan.uploads.append(s)
                plan.forced.append(s)
            elif s.path in prefer_remote and down:
                plan.downloads.append(s)
                plan.forced.append(s)
            else:
                plan.conflicts.append(s)
        elif s.kind is Kind.UNSAFE:
            plan.unsafe.append(s)
        else:
            plan.unregistered.append(s)
    return plan
