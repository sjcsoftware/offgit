"""Error types and the exit-code contract.

Exit codes (stable, documented in README and docs/protocol.md):

* 0 success / no-op (``status`` reports dirty files as data, not failure)
* 1 unexpected internal or local I/O failure
* 2 usage, configuration, invalid path, wrong directory, not registered
* 3 connectivity, authentication, protocol, timeout, server-side failure
* 4 unresolved conflict, or stale compare-and-swap after bounded retries
* 5 partial or unknown mutation outcome, or recovery required
"""

from __future__ import annotations

from typing import Any

EXIT_OK = 0
EXIT_INTERNAL = 1
EXIT_USAGE = 2
EXIT_CONNECTIVITY = 3
EXIT_CONFLICT = 4
EXIT_PARTIAL = 5


class OffgitError(Exception):
    """Base error. ``code`` is a stable machine-readable identifier."""

    exit_code = EXIT_INTERNAL
    default_code = "internal_error"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        hint: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code or self.default_code
        self.hint = hint
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.hint:
            data["hint"] = self.hint
        if self.details:
            data["details"] = self.details
        return data


class UsageError(OffgitError):
    exit_code = EXIT_USAGE
    default_code = "usage_error"


class ConfigError(UsageError):
    default_code = "config_error"


class PathError(UsageError):
    default_code = "invalid_path"


class RepoError(UsageError):
    default_code = "repository_error"


class IdentityError(UsageError):
    default_code = "invalid_remote"


class ConnectivityError(OffgitError):
    exit_code = EXIT_CONNECTIVITY
    default_code = "connectivity_error"


class ProtocolError(ConnectivityError):
    default_code = "protocol_error"


class ServerError(ConnectivityError):
    """The server answered with a structured error that is not more specific."""

    default_code = "server_error"


class ConflictError(OffgitError):
    exit_code = EXIT_CONFLICT
    default_code = "conflict"


class PartialError(OffgitError):
    exit_code = EXIT_PARTIAL
    default_code = "partial_failure"


class RecoveryRequired(OffgitError):
    exit_code = EXIT_PARTIAL
    default_code = "recovery_required"


class UnsafeLocalFile(PathError):
    """A local path failed a safety check (symlink, special file, not ignored...)."""

    default_code = "unsafe_path"


class LocalChangedError(OffgitError):
    """A local file changed while offgit was working on it."""

    exit_code = EXIT_CONFLICT
    default_code = "local_changed"
