"""Self-update for ``offgit`` (client) and ``offgitd`` (server).

The client upgrades itself with whichever tool installed it (uv tool, pipx, or
the virtualenv's pip). The server re-runs the release's own installer, which
snapshots the store, upgrades ``/opt/offgit/venv`` and refreshes the units.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
import urllib.request
from pathlib import Path

PYPI_JSON = "https://pypi.org/pypi/offgit/json"
INSTALLER_URL = (
    "https://raw.githubusercontent.com/sjcsoftware/offgit/v{version}/deploy/install-server.sh"
)
SERVER_VENV = Path("/opt/offgit/venv")
_VERSION_RE = re.compile(r"^[0-9]+(\.[0-9]+){1,3}([a-z]+[0-9]*)?$")


class UpdateError(Exception):
    pass


def _fetch(url: str, limit: int, timeout: float = 20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "offgit-updater"})  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            data = resp.read(limit + 1)
    except OSError as exc:
        raise UpdateError(f"cannot reach {url.split('/')[2]}: {exc}") from exc
    if len(data) > limit:
        raise UpdateError(f"response from {url.split('/')[2]} is unexpectedly large")
    return data


def validate_version(v: str) -> str:
    if not _VERSION_RE.match(v):
        raise UpdateError(f"invalid version {v!r}")
    return v


def latest_version() -> str:
    try:
        info = json.loads(_fetch(PYPI_JSON, 4 * 1024 * 1024))["info"]
        return validate_version(str(info["version"]))
    except (ValueError, KeyError, TypeError) as exc:
        raise UpdateError("unexpected response from PyPI") from exc


def version_key(v: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"[0-9]+", v.split("+", maxsplit=1)[0])[:4])


def is_newer(candidate: str, current: str) -> bool:
    return version_key(candidate) > version_key(current)


def client_install_method() -> str:
    """How this offgit was installed: uv, pipx, venv or system."""
    prefix = Path(sys.prefix).resolve()
    parts = prefix.parts
    if prefix.name == "offgit" and "tools" in parts and any("uv" in p for p in parts):
        return "uv"
    if prefix.name == "offgit" and "venvs" in parts and any("pipx" in p for p in parts):
        return "pipx"
    if sys.prefix != sys.base_prefix:
        return "venv"
    return "system"


def client_upgrade_argv(method: str, version: str) -> list[str]:
    # The version came from PyPI's live JSON API; bypass the installers' cached index so a
    # release published minutes ago is found.
    spec = f"offgit=={validate_version(version)}"
    if method == "uv":
        uv = shutil.which("uv")
        if not uv:
            raise UpdateError("offgit was installed with uv, but 'uv' is not on PATH")
        return [uv, "tool", "install", "--force", "--refresh-package", "offgit", spec]
    if method == "pipx":
        pipx = shutil.which("pipx")
        if not pipx:
            raise UpdateError("offgit was installed with pipx, but 'pipx' is not on PATH")
        return [pipx, "install", "--force", "--pip-args=--no-cache-dir", spec]
    if method == "venv":
        return [sys.executable, "-m", "pip", "install", "--upgrade", "--no-cache-dir", spec]
    raise UpdateError(
        "offgit is installed in a system Python; reinstall it with "
        "'uv tool install offgit' or 'pipx install offgit' to enable updates"
    )


def server_installer(version: str) -> bytes:
    data = _fetch(INSTALLER_URL.format(version=validate_version(version)), 512 * 1024)
    if not data.startswith(b"#!/usr/bin/env bash"):
        raise UpdateError("downloaded installer does not look like the offgit installer")
    return data


def is_managed_server_install() -> bool:
    return Path(sys.prefix).resolve() == SERVER_VENV.resolve() if SERVER_VENV.exists() else False
