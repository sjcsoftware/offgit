"""Per-worktree client metadata under ``<absolute git dir>/offgit/``.

* ``state.json``   verified bases per path, server identity/epoch (schema v1)
* ``lock``         advisory lock serializing offgit writers in this worktree
* ``pending.json`` request that was sent but whose outcome is not yet known
* ``recovery/<operation-id>/`` pull journals and exact pre-write local bytes

Nothing here is inside the working tree, so it never shows up in ``git status``.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import secrets
import shutil
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from offgit.config import atomic_write_private
from offgit.errors import OffgitError, RecoveryRequired
from offgit.hashing import is_sha256
from offgit.paths import validate_rel_path

STATE_SCHEMA = 1


def utcnow() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class FileBase:
    base_sha256: str
    base_registered: bool = True
    base_revision: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_sha256": self.base_sha256,
            "base_registered": self.base_registered,
            "base_revision": self.base_revision,
        }


@dataclass
class State:
    project_id: str
    canonical_remote: str
    remote_name: str
    server_id: str | None = None
    server_epoch: str | None = None
    last_seen_revision: int = 0
    files: dict[str, FileBase] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": STATE_SCHEMA,
            "project_id": self.project_id,
            "canonical_remote": self.canonical_remote,
            "remote_name": self.remote_name,
            "server_id": self.server_id,
            "server_epoch": self.server_epoch,
            "last_seen_revision": self.last_seen_revision,
            "files": {p: fb.to_dict() for p, fb in sorted(self.files.items())},
        }

    @classmethod
    def from_dict(cls, data: Any) -> State:
        if not isinstance(data, dict) or data.get("schema_version") != STATE_SCHEMA:
            raise ValueError("unsupported state schema")
        files: dict[str, FileBase] = {}
        raw_files = data.get("files", {})
        if not isinstance(raw_files, dict):
            raise ValueError("files must be an object")
        for path, fb in raw_files.items():
            validate_rel_path(path)
            if not isinstance(fb, dict) or not is_sha256(fb.get("base_sha256")):
                raise ValueError(f"invalid base for {path}")
            files[path] = FileBase(
                base_sha256=fb["base_sha256"],
                base_registered=bool(fb.get("base_registered", True)),
                base_revision=int(fb.get("base_revision", 0)),
            )
        if not is_sha256(data.get("project_id")) or not isinstance(
            data.get("canonical_remote"), str
        ):
            raise ValueError("invalid project identity")
        return cls(
            project_id=data["project_id"],
            canonical_remote=data["canonical_remote"],
            remote_name=str(data.get("remote_name", "origin")),
            server_id=data.get("server_id"),
            server_epoch=data.get("server_epoch"),
            last_seen_revision=int(data.get("last_seen_revision", 0)),
            files=files,
        )


class LocalStore:
    def __init__(self, git_dir: str) -> None:
        self.dir = Path(git_dir) / "offgit"

    # -- paths ---------------------------------------------------------------
    @property
    def state_path(self) -> Path:
        return self.dir / "state.json"

    @property
    def pending_path(self) -> Path:
        return self.dir / "pending.json"

    @property
    def recovery_dir(self) -> Path:
        return self.dir / "recovery"

    @property
    def staging_dir(self) -> Path:
        """Downloads of large files land here (verified) before being moved into place."""
        return self.dir / "staging"

    @property
    def settings_path(self) -> Path:
        return self.dir / "settings.json"

    def _ensure_dir(self) -> None:
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    # -- lock ----------------------------------------------------------------
    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        self._ensure_dir()
        fd = os.open(
            self.dir / "lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600
        )
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise OffgitError(
                    "another offgit command is running in this worktree",
                    code="locked",
                    hint="Wait for it to finish and retry",
                ) from exc
            yield
        finally:
            os.close(fd)

    # -- state ---------------------------------------------------------------
    def load(self) -> State | None:
        try:
            raw = self.state_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        try:
            return State.from_dict(json.loads(raw))
        except (ValueError, TypeError) as exc:
            raise RecoveryRequired(
                f"local offgit state is unreadable: {self.state_path}",
                code="state_corrupt",
                hint="Move the file aside; offgit then treats this worktree as first use "
                "(differences become conflicts, nothing is overwritten)",
            ) from exc

    def save(self, state: State) -> None:
        self._ensure_dir()
        atomic_write_private(self.state_path, json.dumps(state.to_dict(), indent=2) + "\n")

    # -- per-worktree settings (remote selection) -----------------------------
    def load_settings(self) -> dict[str, Any]:
        try:
            data = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def save_settings(self, data: dict[str, Any]) -> None:
        self._ensure_dir()
        atomic_write_private(self.settings_path, json.dumps(data, indent=2) + "\n")

    # -- pending mutation ------------------------------------------------------
    def write_pending(self, record: dict[str, Any]) -> None:
        self._ensure_dir()
        atomic_write_private(self.pending_path, json.dumps(record, indent=2) + "\n")

    def load_pending(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self.pending_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except ValueError as exc:
            raise RecoveryRequired(
                f"pending-operation record is unreadable: {self.pending_path}",
                code="pending_corrupt",
            ) from exc
        return data if isinstance(data, dict) else None

    def clear_pending(self) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.pending_path.unlink()

    # -- recovery journals ----------------------------------------------------
    def new_operation_dir(self) -> tuple[str, Path]:
        op_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(4)
        path = self.recovery_dir / op_id
        path.mkdir(mode=0o700, parents=True)
        return op_id, path

    def write_journal(self, op_dir: Path, journal: dict[str, Any]) -> None:
        atomic_write_private(op_dir / "journal.json", json.dumps(journal, indent=2) + "\n")

    def open_journals(self) -> list[tuple[Path, dict[str, Any]]]:
        """Journals whose operation did not finish cleanly."""
        out: list[tuple[Path, dict[str, Any]]] = []
        if not self.recovery_dir.exists():
            return out
        for d in sorted(self.recovery_dir.iterdir()):
            jp = d / "journal.json"
            if not jp.is_file():
                continue
            try:
                j = json.loads(jp.read_text(encoding="utf-8"))
            except ValueError:
                out.append((d, {"status": "corrupt"}))
                continue
            if isinstance(j, dict) and j.get("status") == "applying":
                out.append((d, j))
        return out

    def recovery_entries(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not self.recovery_dir.exists():
            return out
        for d in sorted(self.recovery_dir.iterdir()):
            jp = d / "journal.json"
            try:
                j = json.loads(jp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            out.append(
                {
                    "operation_id": d.name,
                    "directory": str(d),
                    "status": j.get("status"),
                    "operation": j.get("operation"),
                    "paths": [e.get("path") for e in j.get("entries", [])],
                }
            )
        return out

    def remove_operation_dir(self, op_dir: Path) -> None:
        if op_dir.parent == self.recovery_dir:
            shutil.rmtree(op_dir, ignore_errors=True)
