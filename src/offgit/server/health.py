"""Backup health file (outside the authoritative DB; never included in backups)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from offgit.config import atomic_write_private


def read_health(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return {"corrupt": True}
    return data if isinstance(data, dict) else {"corrupt": True}


def write_health(path: Path, data: dict[str, Any]) -> None:
    atomic_write_private(path, json.dumps(data, indent=2, sort_keys=True) + "\n")


def _age_seconds(ts: str | None) -> int | None:
    if not ts:
        return None
    try:
        when = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    except ValueError:
        return None
    return max(0, int((datetime.now(UTC) - when).total_seconds()))


def health_summary(path: Path) -> dict[str, Any]:
    """Sanitized summary safe to return over RPC (no errors, paths or IDs)."""
    data = read_health(path)
    if not data:
        return {"configured": False}
    if data.get("corrupt"):
        return {"configured": True, "state": "unknown"}
    age = _age_seconds(data.get("last_success_at"))
    return {
        "configured": True,
        "last_result": data.get("last_result")
        if data.get("last_result") in ("ok", "failed")
        else None,
        "last_success_at": data.get("last_success_at"),
        "last_attempt_at": data.get("last_attempt_at"),
        "last_success_age_seconds": age,
        "skipped_large_files": int((data.get("skipped_large") or {}).get("count", 0)),
    }


def ensure_private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
