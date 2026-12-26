"""What the server has that this machine lacks, and which part of it to pull (no I/O).

``diff --stat``, ``pull --select`` and ``pull PATH...`` all use this module, so the list
that is shown and the files that are pulled cannot disagree.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterable
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any

from offgit.errors import PathError, UsageError
from offgit.paths import validate_rel_path
from offgit.reconcile import FileStatus, Kind, Observation

STATES = {Kind.MISSING: "new", Kind.REMOTE_AHEAD: "changed", Kind.CONFLICT: "conflict"}


@dataclass(frozen=True)
class Change:
    path: str
    state: str  # new, changed, conflict; or local_ahead, unsafe, unregistered
    size: int | None  # on the server
    local_size: int | None
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "state": self.state,
            "server_size": self.size,
            "local_size": self.local_size,
            "detail": self.detail,
        }


@dataclass
class Listing:
    """``changes`` is numbered from 1 in this order; ``others`` are never pulled."""

    changes: list[Change] = field(default_factory=list)
    others: list[Change] = field(default_factory=list)

    @classmethod
    def build(cls, statuses: list[FileStatus], obs: dict[str, Observation]) -> Listing:
        out = cls()
        for s in sorted(statuses, key=lambda s: s.path):
            if s.kind is Kind.IN_SYNC:
                continue
            ob = obs[s.path]
            state = STATES.get(s.kind)
            change = Change(
                s.path,
                state or s.kind.value,
                s.remote_size,
                ob.size if ob.exists else None,
                s.detail,
            )
            (out.changes if state else out.others).append(change)
        return out

    def having(self, state: str) -> list[Change]:
        return [c for c in (*self.changes, *self.others) if c.state == state]

    def totals(self) -> dict[str, int]:
        pull = [c for c in self.changes if c.state != "conflict"]
        conflicts = self.having("conflict")
        return {
            "pull_count": len(pull),
            "pull_bytes": size_of(pull),
            "conflict_count": len(conflicts),
            "conflict_bytes": size_of(conflicts),
        }


def size_of(changes: Iterable[Change]) -> int:
    return sum(c.size or 0 for c in changes)


# ---------------------------------------------------------------------------
# paths, directories and globs


def _match_glob(pattern: tuple[str, ...], parts: tuple[str, ...], dir_only: bool) -> bool:
    """Whether ``pattern`` names the path ``parts`` or a directory above it."""
    if not pattern:
        return bool(parts) or not dir_only
    if pattern[0] == "**":
        if len(pattern) == 1:
            return bool(parts)
        return any(_match_glob(pattern[1:], parts[i:], dir_only) for i in range(len(parts)))
    return (
        bool(parts)
        and fnmatchcase(parts[0], pattern[0])
        and _match_glob(pattern[1:], parts[1:], dir_only)
    )


def match_pattern(pattern: str, paths: Iterable[str]) -> set[str]:
    """Paths named by a file, a directory (everything below it) or a glob.

    ``*``, ``?`` and ``[...]`` stay within one path component, ``**`` spans any number.
    """
    p = pattern
    while p.startswith("./"):
        p = p[2:].lstrip("/")
    dir_only = p.endswith("/")
    if pattern and p in ("", "."):
        return set(paths)
    if dir_only:
        p = p.rstrip("/")
    if any(ch in p for ch in "*?["):
        comps = tuple(p.split("/"))
        if "" in comps or "." in comps or ".." in comps:
            raise PathError(f"Pattern must be relative to the project root: {pattern!r}")
        return {x for x in paths if _match_glob(comps, tuple(x.split("/")), dir_only)}
    validate_rel_path(p)
    return {x for x in paths if (x == p and not dir_only) or x.startswith(p + "/")}


def resolve_patterns(patterns: Iterable[str], paths: Iterable[str]) -> set[str]:
    known = list(paths)
    out: set[str] = set()
    unmatched = []
    for pattern in patterns:
        hit = match_pattern(pattern, known)
        if not hit:
            unmatched.append(pattern)
        out |= hit
    if unmatched:
        raise UsageError(
            f"No registered file matches: {', '.join(unmatched)}",
            code="no_match",
            hint="'offgit list' shows the registered files; quote globs so the shell keeps them",
        )
    return out


# ---------------------------------------------------------------------------
# interactive input

ALL = "all"
_NUMBERS = re.compile(r"([0-9]+)(?:-([0-9]+))?")


def parse_selection(text: str, listing: Listing) -> set[str]:
    """Paths chosen by ``1,3,5-9``, paths, directories, globs or ``all``.

    Items are separated by commas or spaces; a path containing either can be typed alone
    or quoted.  Numbers and ``all`` win over files of the same name (type ``./1``).
    """
    paths = [c.path for c in listing.changes]
    # Unsafe files are not numbered, but a directory that contains one must not hide it.
    known = [*paths, *(c.path for c in listing.having("unsafe"))]

    def one(token: str) -> set[str] | None:
        if token == ALL:
            return set(paths)
        m = _NUMBERS.fullmatch(token)
        if m is None:
            return match_pattern(token, known) or None
        first, last = int(m[1]), int(m[2] or m[1])
        if not 1 <= first <= last <= len(paths):
            raise UsageError(f"{token} is not in the list (1-{len(paths)})", code="bad_selection")
        return set(paths[first - 1 : last])

    def literal(token: str) -> set[str] | None:
        keyword = token == ALL or _NUMBERS.fullmatch(token)
        return {token} if token in known and not keyword else None

    text = text.strip()
    if exact := literal(text):
        return exact
    out: set[str] = set()
    rest = []
    for piece in text.split(","):
        if exact := literal(piece.strip()):
            out |= exact
        else:
            rest.append(piece)
    try:
        lexer = shlex.shlex(",".join(rest), posix=True, punctuation_chars=False)
        lexer.whitespace = " \t,"
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError as exc:
        raise UsageError(f"Cannot read the selection: {exc}", code="bad_selection") from exc
    for token in tokens:
        hit = one(token)
        if hit is None:
            raise UsageError(f"{token} matches nothing in the list", code="bad_selection")
        out |= hit
    if not out:
        raise UsageError("Nothing selected", code="bad_selection")
    return out


def group_directories(changes: list[Change], limit: int = 15) -> list[tuple[str, int, int]]:
    """``(directory/, files, bytes)`` where the list first branches, for a short overview."""
    prefix = ""
    while True:
        groups: dict[str, list[Change]] = {}
        for c in changes:
            head, sep, _rest = c.path[len(prefix) :].partition("/")
            groups.setdefault(prefix + head + "/" if sep else "", []).append(c)
        if len(groups) == 1 and "" not in groups:
            prefix = next(iter(groups))
            continue
        break
    rows = [(d, len(cs), size_of(cs)) for d, cs in groups.items() if d]
    if prefix:
        rows.insert(0, (prefix, len(changes), size_of(changes)))
    return rows[:limit]
