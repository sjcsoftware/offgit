"""Server-side settings (``/etc/offgit/server.toml``, overridable by ``OFFGIT_SERVER_CONFIG``).

The RPC never accepts filesystem paths, commands or credentials from callers;
everything path-like comes from this root-owned file.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from offgit.protocol import clamp_limits

DEFAULT_CONFIG_PATH = "/etc/offgit/server.toml"
DEFAULT_DATA_DIR = "/var/lib/offgit"


class SettingsError(Exception):
    pass


@dataclass
class BackupSettings:
    restic_bin: str = "restic"
    repository: str = "rclone:gdrive:offgit/restic"
    password_file: str | None = None  # default: <data_dir>/secrets/restic-password
    rclone_config: str | None = None  # passed as RCLONE_CONFIG when set
    host_tag: str = "offgit"
    tag: str = "offgit"
    timeout_seconds: int = 3600
    keep_hourly: int = 24
    keep_daily: int = 14
    keep_weekly: int = 8
    keep_monthly: int = 6


@dataclass
class ServerSettings:
    data_dir: Path = Path(DEFAULT_DATA_DIR)
    limits: dict[str, int] = field(default_factory=lambda: clamp_limits({}))
    busy_timeout_ms: int = 5000
    lock_timeout_seconds: float = 15.0
    # Bytes kept free on the data filesystem; None = min(1 GiB, 5% of the filesystem).
    free_space_reserve_bytes: int | None = None
    backup: BackupSettings = field(default_factory=BackupSettings)
    config_path: Path | None = None

    @property
    def store_path(self) -> Path:
        return self.data_dir / "store.sqlite3"

    @property
    def blobs_dir(self) -> Path:
        return self.data_dir / "blobs"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def locks_dir(self) -> Path:
        return self.data_dir / "locks"

    @property
    def stage_dir(self) -> Path:
        return self.data_dir / "backup-stage"

    @property
    def health_path(self) -> Path:
        return self.data_dir / "backup-health.json"

    @property
    def repo_id_path(self) -> Path:
        return self.data_dir / "backup-repository-id"

    @property
    def pre_restore_dir(self) -> Path:
        return self.data_dir / "pre-restore"

    @property
    def password_file(self) -> Path:
        if self.backup.password_file:
            return Path(self.backup.password_file)
        return self.data_dir / "secrets" / "restic-password"


def _check_abs(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.startswith("/") or "\0" in value:
        raise SettingsError(f"{name} must be an absolute path")
    return value


def load_settings(path: str | None = None) -> ServerSettings:
    path = path or os.environ.get("OFFGIT_SERVER_CONFIG") or DEFAULT_CONFIG_PATH
    p = Path(path)
    settings = ServerSettings(config_path=p if p.exists() else None)
    if not p.exists():
        if os.environ.get("OFFGIT_SERVER_CONFIG"):
            raise SettingsError(f"server config {p} does not exist")
        return settings
    try:
        raw = tomllib.loads(p.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise SettingsError(f"cannot read server config {p}: {exc}") from exc
    allowed = {
        "data_dir",
        "limits",
        "busy_timeout_ms",
        "lock_timeout_seconds",
        "free_space_reserve_bytes",
        "backup",
    }
    unknown = set(raw) - allowed
    if unknown:
        raise SettingsError(f"unknown keys in {p}: {sorted(unknown)}")
    if "data_dir" in raw:
        settings.data_dir = Path(_check_abs(raw["data_dir"], "data_dir"))
    if "limits" in raw:
        if not isinstance(raw["limits"], dict):
            raise SettingsError("[limits] must be a table")
        try:
            settings.limits = clamp_limits(raw["limits"])
        except ValueError as exc:
            raise SettingsError(str(exc)) from exc
    if "busy_timeout_ms" in raw:
        val = raw["busy_timeout_ms"]
        if not isinstance(val, int) or not 1 <= val <= 120_000:
            raise SettingsError("busy_timeout_ms must be 1..120000")
        settings.busy_timeout_ms = val
    if "lock_timeout_seconds" in raw:
        val = raw["lock_timeout_seconds"]
        if not isinstance(val, int | float) or not 0 <= val <= 600:
            raise SettingsError("lock_timeout_seconds must be 0..600")
        settings.lock_timeout_seconds = float(val)
    if "free_space_reserve_bytes" in raw:
        val = raw["free_space_reserve_bytes"]
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise SettingsError("free_space_reserve_bytes must be a non-negative integer")
        settings.free_space_reserve_bytes = val
    if "backup" in raw:
        b = raw["backup"]
        if not isinstance(b, dict):
            raise SettingsError("[backup] must be a table")
        known = set(BackupSettings.__dataclass_fields__)
        unknown_b = set(b) - known
        if unknown_b:
            raise SettingsError(f"unknown [backup] keys: {sorted(unknown_b)}")
        for key in ("password_file", "rclone_config"):
            if key in b:
                _check_abs(b[key], f"backup.{key}")
        if "restic_bin" in b and not (
            isinstance(b["restic_bin"], str) and b["restic_bin"] and "\0" not in b["restic_bin"]
        ):
            raise SettingsError("backup.restic_bin invalid")
        for key in ("keep_hourly", "keep_daily", "keep_weekly", "keep_monthly", "timeout_seconds"):
            if key in b and (not isinstance(b[key], int) or b[key] < 0):
                raise SettingsError(f"backup.{key} must be a non-negative integer")
        settings.backup = BackupSettings(**b)
    return settings
