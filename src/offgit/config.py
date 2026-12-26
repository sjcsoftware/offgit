"""Global client configuration (``$XDG_CONFIG_HOME/offgit/config.toml``).

Precedence: command-line flags > ``OFFGIT_CONFIG`` (path override) > default path.
The file never contains passwords or key material, only an optional *path* to
an SSH identity file.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import socket
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from offgit.errors import ConfigError

DEFAULT_SERVER_BINARY = "/opt/offgit/venv/bin/offgitd"
DEFAULT_CONNECT_TIMEOUT = 10
DEFAULT_OPERATION_TIMEOUT = 120
DEFAULT_STALL_TIMEOUT = 60

_HOST_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,252}$")
_USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9._-]{0,31}$")
_BIN_RE = re.compile(r"^/[A-Za-z0-9._/+-]{1,255}$")
_REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
_DEVICE_RE = re.compile(r"[^A-Za-z0-9._-]")


def config_path() -> Path:
    override = os.environ.get("OFFGIT_CONFIG")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "offgit" / "config.toml"


def default_device_name() -> str:
    name = _DEVICE_RE.sub("-", socket.gethostname().split(".")[0])[:64]
    return name or "device"


def validate_host(host: str) -> str:
    if not isinstance(host, str) or not _HOST_RE.match(host) or ".." in host:
        raise ConfigError(
            f"Invalid server host {host!r}",
            hint="Use a host name, Tailscale name, IP address or ~/.ssh/config alias",
        )
    return host


def validate_user(user: str) -> str:
    if not isinstance(user, str) or not _USER_RE.match(user):
        raise ConfigError(f"Invalid SSH user name {user!r}")
    return user


def validate_port(port: int) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ConfigError(f"Invalid SSH port {port!r}")
    return port


def validate_identity(path: str) -> str:
    if not isinstance(path, str) or not path or path.startswith("-") or "\n" in path:
        raise ConfigError(f"Invalid identity file path {path!r}")
    if "\0" in path:
        raise ConfigError("Identity file path contains NUL")
    return path


def validate_server_binary(path: str) -> str:
    if not isinstance(path, str) or not _BIN_RE.match(path) or "/../" in path + "/":
        raise ConfigError(
            f"Invalid server binary path {path!r}",
            hint="Use an absolute path such as /opt/offgit/venv/bin/offgitd",
        )
    return path


def validate_remote_name(name: str) -> str:
    if not isinstance(name, str) or not _REMOTE_RE.match(name):
        raise ConfigError(f"Invalid Git remote name {name!r}")
    return name


@dataclass
class ServerConfig:
    host: str
    user: str | None = None
    port: int | None = None
    identity_file: str | None = None
    connect_timeout: int = DEFAULT_CONNECT_TIMEOUT
    operation_timeout: int = DEFAULT_OPERATION_TIMEOUT
    server_binary: str = DEFAULT_SERVER_BINARY
    stall_timeout: int = DEFAULT_STALL_TIMEOUT

    def validate(self) -> None:
        validate_host(self.host)
        if self.user is not None:
            validate_user(self.user)
        if self.port is not None:
            validate_port(self.port)
        if self.identity_file is not None:
            validate_identity(self.identity_file)
        for name in ("connect_timeout", "operation_timeout", "stall_timeout"):
            val = getattr(self, name)
            if isinstance(val, bool) or not isinstance(val, int) or not 1 <= val <= 3600:
                raise ConfigError(f"Invalid {name} {val!r} (1..3600 seconds)")
        validate_server_binary(self.server_binary)

    @property
    def remote_command(self) -> str:
        return f"{self.server_binary} rpc"


@dataclass
class Config:
    server: ServerConfig | None = None
    default_remote: str = "origin"
    device_name: str = field(default_factory=default_device_name)
    host_aliases: dict[str, str] = field(default_factory=dict)
    path: Path | None = None

    def require_server(self) -> ServerConfig:
        if self.server is None:
            raise ConfigError(
                "offgit is not configured",
                code="not_configured",
                hint="Run: offgit configure --host HOST --user USER",
            )
        return self.server

    def validate(self) -> None:
        if self.server is not None:
            self.server.validate()
        validate_remote_name(self.default_remote)
        if not re.match(r"^[A-Za-z0-9._-]{1,64}$", self.device_name):
            raise ConfigError(f"Invalid device_name {self.device_name!r}")
        for alias, target in self.host_aliases.items():
            validate_host(alias)
            validate_host(target)

    def sanitized(self) -> dict[str, Any]:
        """Configuration suitable for printing (no secrets are stored, but stay minimal)."""
        server = None
        if self.server is not None:
            server = {
                "host": self.server.host,
                "user": self.server.user,
                "port": self.server.port,
                "identity_file": self.server.identity_file,
                "connect_timeout": self.server.connect_timeout,
                "operation_timeout": self.server.operation_timeout,
                "stall_timeout": self.server.stall_timeout,
                "server_binary": self.server.server_binary,
            }
        return {
            "path": str(self.path) if self.path else None,
            "server": server,
            "default_remote": self.default_remote,
            "device_name": self.device_name,
            "host_aliases": dict(self.host_aliases),
        }


_ALLOWED_TOP = {"server", "client", "host_aliases"}
_ALLOWED_SERVER = {
    "host",
    "user",
    "port",
    "identity_file",
    "connect_timeout",
    "operation_timeout",
    "stall_timeout",
    "server_binary",
}
_ALLOWED_CLIENT = {"default_remote", "device_name"}


def load_config(path: Path | None = None) -> Config:
    path = path or config_path()
    if not path.exists():
        return Config(path=path)
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Cannot read config {path}: {exc}") from exc
    unknown = set(raw) - _ALLOWED_TOP
    if unknown:
        raise ConfigError(f"Unknown config sections in {path}: {sorted(unknown)}")
    cfg = Config(path=path)
    srv = raw.get("server")
    if srv is not None:
        if not isinstance(srv, dict) or set(srv) - _ALLOWED_SERVER or "host" not in srv:
            raise ConfigError(f"Invalid [server] section in {path}")
        cfg.server = ServerConfig(**srv)
    cli = raw.get("client", {})
    if not isinstance(cli, dict) or set(cli) - _ALLOWED_CLIENT:
        raise ConfigError(f"Invalid [client] section in {path}")
    if "default_remote" in cli:
        cfg.default_remote = cli["default_remote"]
    if "device_name" in cli:
        cfg.device_name = cli["device_name"]
    aliases = raw.get("host_aliases", {})
    if not isinstance(aliases, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in aliases.items()
    ):
        raise ConfigError(f"Invalid [host_aliases] section in {path}")
    cfg.host_aliases = {k.lower(): v.lower() for k, v in aliases.items()}
    try:
        cfg.validate()
    except ConfigError as exc:
        raise ConfigError(f"{path}: {exc.message}", hint=exc.hint) from exc
    return cfg


def _toml_str(value: str) -> str:
    # JSON string escapes are a subset of TOML basic-string escapes.
    return json.dumps(value, ensure_ascii=True)


def dump_config(cfg: Config) -> str:
    lines = ["# offgit client configuration (no secrets belong here)", ""]
    if cfg.server is not None:
        s = cfg.server
        lines.append("[server]")
        lines.append(f"host = {_toml_str(s.host)}")
        if s.user is not None:
            lines.append(f"user = {_toml_str(s.user)}")
        if s.port is not None:
            lines.append(f"port = {int(s.port)}")
        if s.identity_file is not None:
            lines.append(f"identity_file = {_toml_str(s.identity_file)}")
        lines.append(f"connect_timeout = {int(s.connect_timeout)}")
        lines.append(f"operation_timeout = {int(s.operation_timeout)}")
        if s.stall_timeout != DEFAULT_STALL_TIMEOUT:
            # clients before 0.1.7 reject a config that contains this key
            lines.append(f"stall_timeout = {int(s.stall_timeout)}")
        lines.append(f"server_binary = {_toml_str(s.server_binary)}")
        lines.append("")
    lines.append("[client]")
    lines.append(f"default_remote = {_toml_str(cfg.default_remote)}")
    lines.append(f"device_name = {_toml_str(cfg.device_name)}")
    lines.append("")
    if cfg.host_aliases:
        lines.append("[host_aliases]")
        for k in sorted(cfg.host_aliases):
            lines.append(f"{_toml_str(k)} = {_toml_str(cfg.host_aliases[k])}")
        lines.append("")
    text = "\n".join(lines)
    tomllib.loads(text)  # self-check: our writer must produce valid TOML
    return text


def atomic_write_private(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically with mode 0600 (parent dir 0700 if created)."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    dfd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def save_config(cfg: Config, path: Path | None = None) -> Path:
    cfg.validate()
    path = path or cfg.path or config_path()
    atomic_write_private(path, dump_config(cfg))
    cfg.path = path
    return path
