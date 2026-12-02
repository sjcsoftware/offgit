"""Canonical project identity derived from a Git remote URL.

The canonical identity is a conservative, credential-free string such as
``github.com/reflopai/reflop``.  The project key is the hex SHA-256 of
``"offgit:v1:" + canonical``.  Nothing here ever contacts the remote.

Rules (see docs/architecture.md, "Project identity"):

* Accepted forms: ``https://host[:port]/path``, ``ssh://[user@]host[:port]/path``
  and SCP-like ``[user@]host:path``.  Everything else (local paths,
  ``file://``, ``http://``, ``git://``, ``ext::`` ...) is rejected.
* Userinfo is stripped and never stored or logged.
* Host is lower-cased; it must be an ASCII DNS-style name (optionally mapped
  through explicit ``host_aliases`` from the global config).
* A terminal ``.git`` and trailing slash are removed.
* ``github.com``: exactly ``owner/repo``; owner and repo are lower-cased
  because GitHub treats them case-insensitively.
* Other hosts keep path case.  Default ports (443 for https, 22 for ssh)
  collapse to ``host/path``; non-default ports are namespaced by scheme as
  ``https://host:8443/path`` / ``ssh://host:2222/path`` so different services
  never collide.
* Query strings, fragments, percent-encoding, whitespace, control characters,
  ``.``/``..`` segments and ``~`` home-relative paths are rejected rather than
  guessed.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass

from offgit.errors import IdentityError

IDENTITY_PREFIX = "offgit:v1:"
GITHUB_HOST = "github.com"

_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST_RE = re.compile(rf"^{_HOST_LABEL}(?:\.{_HOST_LABEL})*$")
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._~+-]+$")
_GH_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_GH_REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_USER_RE = re.compile(r"^[A-Za-z0-9._~+-]+(?::[^@/\s]*)?$")
_SCP_RE = re.compile(r"^(?:(?P<user>[^@/:\s]+)@)?(?P<host>[^@/:\s\[\]]+):(?P<path>.*)$")
_CANON_PORTED_RE = re.compile(
    r"^(?P<scheme>https|ssh)://(?P<host>[^/:]+):(?P<port>[0-9]+)/(?P<path>.+)$"
)
_CANON_PLAIN_RE = re.compile(r"^(?P<host>[^/:]+)/(?P<path>.+)$")

DEFAULT_PORTS = {"https": 443, "ssh": 22}
MAX_URL_LENGTH = 2048


@dataclass(frozen=True)
class ProjectIdentity:
    canonical: str
    project_id: str

    @classmethod
    def from_canonical(cls, canonical: str) -> ProjectIdentity:
        validate_canonical(canonical)
        return cls(canonical=canonical, project_id=project_key(canonical))


def project_key(canonical: str) -> str:
    return hashlib.sha256((IDENTITY_PREFIX + canonical).encode("utf-8")).hexdigest()


def redact_url(url: str) -> str:
    """Remove userinfo (and anything credential-like) for display purposes only."""
    url = url.strip()
    m = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*://)([^/@]*@)?(.*)$", url)
    if m:
        user = m.group(2)
        return m.group(1) + ("***@" if user else "") + m.group(3)
    m2 = _SCP_RE.match(url)
    if m2 and m2.group("user"):
        return "***@" + url.split("@", 1)[1]
    return url


def _check_chars(url: str) -> None:
    if not url:
        raise IdentityError("Git remote URL is empty")
    if len(url) > MAX_URL_LENGTH:
        raise IdentityError("Git remote URL is too long")
    for ch in url:
        if ord(ch) < 0x21 or ord(ch) == 0x7F or ord(ch) > 0x7E:
            raise IdentityError(
                "Git remote URL contains whitespace, control or non-ASCII characters",
                hint="offgit only supports plain ASCII HTTPS/SSH remote URLs",
            )
    if "?" in url or "#" in url:
        raise IdentityError("Git remote URL must not contain a query string or fragment")
    if "%" in url:
        raise IdentityError(
            "Git remote URL contains percent-encoding, which offgit does not normalize",
        )
    if "\\" in url:
        raise IdentityError("Git remote URL must not contain backslashes")


def _normalize_host(host: str, aliases: Mapping[str, str]) -> str:
    host_l = host.lower()
    if host_l in aliases:
        host_l = aliases[host_l].lower()
    if host_l.endswith("."):
        raise IdentityError(f"Remote host {host!r} has a trailing dot")
    if not _HOST_RE.match(host_l) or len(host_l) > 253:
        raise IdentityError(
            f"Remote host {host!r} is not a supported DNS-style host name",
            hint="IPv6 literals, IDN and unusual host names are not supported in v1",
        )
    return host_l


def _split_path(path: str) -> list[str]:
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[: -len(".git")]
        path = path.rstrip("/")
    if not path:
        raise IdentityError("Git remote URL has an empty repository path")
    segments = path.split("/")
    for seg in segments:
        if seg in ("", ".", ".."):
            raise IdentityError("Git remote URL path has empty or dot segments")
        if seg.startswith("~"):
            raise IdentityError(
                "Home-relative (~) remote paths are not supported",
                hint="Use the absolute repository path on the Git server",
            )
        if not _SEGMENT_RE.match(seg):
            raise IdentityError(f"Git remote URL path segment {seg!r} has unsupported characters")
    return segments


def _build(scheme: str, host: str, port: int | None, segments: list[str]) -> str:
    if host == GITHUB_HOST and (port is None or port == DEFAULT_PORTS[scheme]):
        if len(segments) != 2:
            raise IdentityError("GitHub remote must be exactly <owner>/<repo>")
        owner, repo = segments
        if not _GH_OWNER_RE.match(owner) or owner.endswith("-") or "--" in owner:
            raise IdentityError(f"Invalid GitHub owner {owner!r}")
        if not _GH_REPO_RE.match(repo) or repo in (".", ".."):
            raise IdentityError(f"Invalid GitHub repository name {repo!r}")
        return f"{GITHUB_HOST}/{owner.lower()}/{repo.lower()}"
    path = "/".join(segments)
    if port is None or port == DEFAULT_PORTS[scheme]:
        return f"{host}/{path}"
    return f"{scheme}://{host}:{port}/{path}"


def _parse_port(text: str) -> int:
    if not text.isdigit() or text.startswith("0") or len(text) > 5:
        raise IdentityError(f"Invalid port {text!r} in Git remote URL")
    port = int(text)
    if not 1 <= port <= 65535:
        raise IdentityError(f"Invalid port {text!r} in Git remote URL")
    return port


def canonicalize(url: str, aliases: Mapping[str, str] | None = None) -> str:
    """Return the canonical identity for a Git remote URL or raise IdentityError."""
    aliases = {k.lower(): v for k, v in (aliases or {}).items()}
    _check_chars(url)

    scheme_match = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*)://(.*)$", url)
    if scheme_match:
        scheme = scheme_match.group(1).lower()
        rest = scheme_match.group(2)
        if scheme not in ("https", "ssh"):
            raise IdentityError(
                f"Unsupported Git remote scheme {scheme!r}",
                hint="offgit supports https://, ssh:// and SCP-like user@host:path remotes",
            )
        authority, slash, path = rest.partition("/")
        if not slash:
            raise IdentityError("Git remote URL has no repository path")
        if "@" in authority:
            userinfo, _, authority = authority.rpartition("@")
            if not userinfo or not _USER_RE.match(userinfo):
                raise IdentityError("Git remote URL has malformed user information")
        if authority.startswith("["):
            raise IdentityError("IPv6 literal hosts are not supported")
        host, colon, port_text = authority.partition(":")
        port = _parse_port(port_text) if colon else None
        if not host:
            raise IdentityError("Git remote URL has no host")
        host_n = _normalize_host(host, aliases)
        return _build(scheme, host_n, port, _split_path(path))

    if "::" in url:
        raise IdentityError("Git remote helpers (transport::address) are not supported")
    if url.startswith(("/", ".", "~")):
        raise IdentityError(
            "Local filesystem remotes are not supported",
            hint="offgit identifies projects by a network remote such as GitHub",
        )
    scp = _SCP_RE.match(url)
    if not scp:
        raise IdentityError(
            "Unrecognized Git remote URL",
            hint="Expected https://host/owner/repo, ssh://host/owner/repo or user@host:owner/repo",
        )
    user = scp.group("user")
    if user is not None and not _USER_RE.match(user):
        raise IdentityError("Git remote URL has malformed user information")
    host_n = _normalize_host(scp.group("host"), aliases)
    path = scp.group("path")
    if path.startswith("//"):
        raise IdentityError("Malformed SCP-like remote path")
    return _build("ssh", host_n, None, _split_path(path))


def validate_canonical(canonical: str) -> None:
    """Validate a canonical identity string received from elsewhere (e.g. the server side)."""
    if not isinstance(canonical, str) or not canonical or len(canonical) > MAX_URL_LENGTH:
        raise IdentityError("Invalid canonical identity")
    m = _CANON_PORTED_RE.match(canonical)
    if m:
        scheme, host, port_text, path = m.group("scheme", "host", "port", "path")
        port = _parse_port(port_text)
        if port == DEFAULT_PORTS[scheme]:
            raise IdentityError("Canonical identity must not include a default port")
    else:
        m2 = _CANON_PLAIN_RE.match(canonical)
        if not m2:
            raise IdentityError("Invalid canonical identity")
        scheme, host, port, path = "ssh", m2.group("host"), None, m2.group("path")
    if path.endswith(".git"):
        raise IdentityError("Canonical identity must not end in .git")
    if _normalize_host(host, {}) != host:
        raise IdentityError("Canonical identity host is not normalized")
    rebuilt = _build(scheme, host, port, _split_path(path))
    if rebuilt != canonical:
        raise IdentityError("Canonical identity is not in normalized form")


def identity_from_url(url: str, aliases: Mapping[str, str] | None = None) -> ProjectIdentity:
    canonical = canonicalize(url, aliases)
    return ProjectIdentity(canonical=canonical, project_id=project_key(canonical))
