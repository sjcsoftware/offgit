"""Device onboarding: ``offgitd add``, ``offgitd devices``, ``offgitd remove``.

``offgitd add [user@]host`` is run on the server by an administrator, as their
normal account, so that *their* saved SSH setup (``~/.ssh/config``, keys, agent,
known_hosts) is used to reach the device. It then:

1. creates ``~/.ssh/offgit_ed25519`` on the device if it does not exist (the
   private key never leaves the device; only the public key is read back),
2. pins this server's SSH host key in the device's ``~/.ssh/known_hosts`` (only
   if no different key of the same type is already recorded there),
3. authorizes the device key for the ``offgit`` service user, locked to
   ``restrict,command="<offgitd> rpc"`` (via ``sudo -u offgit`` when needed),
4. runs ``offgit configure`` on the device when offgit is installed there.

Everything sent to the device is a fixed script with validated, shell-quoted
values; nothing user-controlled is interpolated unquoted.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import os
import pwd
import re
import shlex
import socket
import struct
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SERVICE_USER = "offgit"
DEFAULT_HOST_KEY = "/etc/ssh/ssh_host_ed25519_key.pub"
DEVICE_KEY = "~/.ssh/offgit_ed25519"
COMMENT_PREFIX = "offgit:"
KEY_TYPES = frozenset(
    {
        "ssh-ed25519",
        "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384",
        "ecdsa-sha2-nistp521",
        "ssh-rsa",
        "sk-ssh-ed25519@openssh.com",
        "sk-ecdsa-sha2-nistp256@openssh.com",
    }
)
_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9._-]{0,31}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,252})$")
_SAFE_PATH_RE = re.compile(r"^/[A-Za-z0-9._/+-]{1,255}$")
_B64_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")


class DeviceError(Exception):
    pass


# --------------------------------------------------------------------------- parsing


@dataclass(frozen=True)
class PublicKey:
    keytype: str
    blob: str
    comment: str = ""

    @property
    def fingerprint(self) -> str:
        digest = hashlib.sha256(base64.b64decode(self.blob)).digest()
        return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def parse_public_key(text: str) -> PublicKey:
    """Parse and structurally verify one OpenSSH public key line (no options)."""
    parts = text.strip().split()
    if len(parts) < 2 or parts[0] not in KEY_TYPES:
        raise DeviceError("not an OpenSSH public key")
    keytype, blob = parts[0], parts[1]
    if not _B64_RE.match(blob) or len(blob) > 16384:
        raise DeviceError("malformed public key data")
    try:
        raw = base64.b64decode(blob, validate=True)
    except ValueError as exc:
        raise DeviceError("malformed public key data") from exc
    if len(raw) < 4:
        raise DeviceError("malformed public key data")
    (n,) = struct.unpack(">I", raw[:4])
    if raw[4 : 4 + n].decode("ascii", "replace") != keytype:
        raise DeviceError("public key type does not match its data")
    comment = " ".join(parts[2:])
    return PublicKey(keytype, blob, comment)


def parse_target(target: str) -> tuple[str | None, str]:
    if not target or target.startswith("-") or any(c.isspace() for c in target):
        raise DeviceError(f"invalid device {target!r}; use HOST or USER@HOST")
    user, sep, host = target.rpartition("@")
    if not sep:
        user, host = "", target
    elif not user:
        raise DeviceError(f"invalid device {target!r}; empty user name")
    if user and not _USER_RE.match(user):
        raise DeviceError(f"invalid user name {user!r}")
    if not _HOST_RE.match(host) or ".." in host:
        raise DeviceError(f"invalid host {host!r}")
    return (user or None), host


def validate_label(label: str) -> str:
    if not _LABEL_RE.match(label):
        raise DeviceError(f"invalid device name {label!r} (letters, digits, . _ -; max 64)")
    return label


def default_label(host: str) -> str:
    short = (
        host.split(".", maxsplit=1)[0]
        if not re.match(r"^[0-9.]+$", host)
        else host.replace(".", "-")
    )
    return validate_label(re.sub(r"[^A-Za-z0-9._-]", "-", short)[:64] or "device")


def forced_command(server_binary: str, server_config: str | None) -> str:
    if not _SAFE_PATH_RE.match(server_binary):
        raise DeviceError(f"unsafe server binary path {server_binary!r}")
    if server_config is None:
        return f"{server_binary} rpc"
    if not _SAFE_PATH_RE.match(server_config):
        raise DeviceError(f"unsafe server config path {server_config!r}")
    return f"env OFFGIT_SERVER_CONFIG={server_config} {server_binary} rpc"


def authorized_line(key: PublicKey, label: str, command: str) -> str:
    return f'restrict,command="{command}" {key.keytype} {key.blob} {COMMENT_PREFIX}{label}'


# --------------------------------------------------------------- authorized_keys file


@dataclass
class Entry:
    line: str
    keytype: str | None
    blob: str | None
    comment: str
    options: str
    is_offgit: bool

    @property
    def name(self) -> str:
        c = self.comment
        return c[len(COMMENT_PREFIX) :] if c.startswith(COMMENT_PREFIX) else c


def _parse_entry(line: str) -> Entry:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return Entry(line, None, None, "", "", False)
    try:
        tokens = shlex.split(stripped, posix=True)
    except ValueError:
        return Entry(line, None, None, "", "", False)
    for i, tok in enumerate(tokens):
        if tok in KEY_TYPES and i + 1 < len(tokens):
            options = " ".join(tokens[:i])
            is_offgit = bool(re.search(r"(offgitd|offgit-server) rpc", options))
            return Entry(line, tok, tokens[i + 1], " ".join(tokens[i + 2 :]), options, is_offgit)
    return Entry(line, None, None, "", "", False)


def read_entries(path: Path) -> list[Entry]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    return [_parse_entry(line) for line in text.splitlines()]


@contextlib.contextmanager
def _locked(path: Path):  # type: ignore[no-untyped-def]
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = path.parent / ".offgit-keys.lock"
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _write_lines(path: Path, lines: list[str]) -> None:
    st = path.stat() if path.exists() else None
    tmp = path.with_name(f".{path.name}.offgit-tmp-{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("".join(line + "\n" for line in lines))
            fh.flush()
            os.fsync(fh.fileno())
        if st is not None and os.geteuid() == 0:
            os.chown(tmp, st.st_uid, st.st_gid)
        elif st is None and os.geteuid() == 0:
            parent = path.parent.stat()
            os.chown(tmp, parent.st_uid, parent.st_gid)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def keys_add(path: Path, key: PublicKey, label: str, command: str) -> str:
    """Append an offgit line for ``key``. Returns 'added' or 'present'. Idempotent."""
    validate_label(label)
    with _locked(path):
        entries = read_entries(path)
        for e in entries:
            if e.blob == key.blob:
                if e.is_offgit and "restrict" in e.options:
                    return "present"
                raise DeviceError(
                    f"this key is already in {path} without the offgit restriction; "
                    "remove that line first"
                )
            if e.is_offgit and e.name == label:
                raise DeviceError(
                    f"device name {label!r} is already used by another key; "
                    f"pick --name or run: offgitd remove {label}"
                )
        _write_lines(path, [e.line for e in entries] + [authorized_line(key, label, command)])
    return "added"


def keys_remove(path: Path, label: str) -> int:
    with _locked(path):
        entries = read_entries(path)
        keep = [e for e in entries if not (e.is_offgit and e.name == label)]
        removed = len(entries) - len(keep)
        if removed:
            _write_lines(path, [e.line for e in keep])
    return removed


def keys_list(path: Path) -> list[dict[str, Any]]:
    out = []
    for e in read_entries(path):
        if e.is_offgit and e.keytype and e.blob:
            try:
                fp = PublicKey(e.keytype, e.blob).fingerprint
            except ValueError:
                fp = "invalid"
            out.append(
                {
                    "name": e.name or "(no name)",
                    "keytype": e.keytype,
                    "fingerprint": fp,
                    "restricted": "restrict" in e.options,
                }
            )
    return out


# ------------------------------------------------------------- privilege plumbing


def service_account(user: str) -> pwd.struct_passwd | None:
    try:
        return pwd.getpwnam(user)
    except KeyError:
        return None


def default_authorized_keys(user: str) -> Path:
    pw = service_account(user)
    if pw is None:
        raise DeviceError(
            f"service user {user!r} does not exist; install the server first "
            "(or pass --authorized-keys)"
        )
    return Path(pw.pw_dir) / ".ssh" / "authorized_keys"


def installed_binary() -> str:
    cand = Path(sys.executable).parent / "offgitd"
    if cand.exists():
        return str(cand)
    raise DeviceError("cannot locate the offgitd executable; pass --server-binary")


def can_write_directly(path: Path, user: str) -> bool:
    if os.geteuid() == 0:
        return True
    pw = service_account(user)
    if pw is not None and os.geteuid() == pw.pw_uid:
        return True
    # The service user's ~/.ssh is 0700, so for an admin even stat() fails: that means
    # "not directly writable" (use sudo), not an error.
    try:
        target = path if path.exists() else path.parent
        return os.access(target, os.W_OK) and os.access(target.parent, os.X_OK)
    except PermissionError:
        return False


def run_keys_op(
    op: str,
    path: Path,
    user: str,
    server_binary: str | None,
    *,
    label: str | None = None,
    key: PublicKey | None = None,
    command: str | None = None,
) -> Any:
    """Run an authorized_keys operation in-process, or via ``sudo -u <service user>``."""
    if can_write_directly(path, user):
        if op == "add":
            assert key and label and command
            return keys_add(path, key, label, command)
        if op == "remove":
            assert label
            return keys_remove(path, label)
        return keys_list(path)
    binary = server_binary or installed_binary()
    argv = ["sudo", "-u", user, "--", binary, "keys", op, "--authorized-keys", str(path)]
    stdin = None
    if op == "add":
        assert key and label and command
        argv += ["--label", label, "--command", command]
        stdin = f"{key.keytype} {key.blob}\n"
    elif op == "remove":
        assert label
        argv += ["--label", label]
    proc = subprocess.run(argv, input=stdin, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout).strip().splitlines()
        raise DeviceError(msg[-1] if msg else f"sudo -u {user} failed")
    import json

    return json.loads(proc.stdout)["result"]


# ------------------------------------------------------------------- remote device


def device_script(label: str, known_hosts_line: str | None, host_pattern: str | None) -> str:
    q = shlex.quote
    lines = [
        "set -e",
        "umask 077",
        'KEY="$HOME/.ssh/offgit_ed25519"',
        'mkdir -p "$HOME/.ssh"',
        'chmod 700 "$HOME/.ssh"',
        'if [ ! -f "$KEY" ]; then',
        f'  ssh-keygen -q -t ed25519 -N "" -C {q(COMMENT_PREFIX + label)} -f "$KEY" </dev/null >/dev/null',
        '  echo "OFFGIT_KEY created"',
        "else",
        '  echo "OFFGIT_KEY existing"',
        "fi",
        'echo "OFFGIT_PUBKEY $(cat "$KEY.pub")"',
    ]
    if known_hosts_line and host_pattern:
        keytype, blob = known_hosts_line.split()[1:3]
        lines += [
            'KH="$HOME/.ssh/known_hosts"',
            'touch "$KH"',
            f'EXISTING=$(ssh-keygen -F {q(host_pattern)} -f "$KH" 2>/dev/null | grep -v "^#" || true)',
            f'if printf "%s\\n" "$EXISTING" | grep -qF {q(" " + blob)}; then',
            '  echo "OFFGIT_KNOWN_HOSTS present"',
            f'elif printf "%s\\n" "$EXISTING" | grep -qF {q(" " + keytype + " ")}; then',
            '  echo "OFFGIT_KNOWN_HOSTS conflict"',
            "else",
            f'  printf "%s\\n" {q(known_hosts_line)} >> "$KH"',
            '  echo "OFFGIT_KNOWN_HOSTS added"',
            "fi",
        ]
    lines += [
        'for c in offgit "$HOME/.local/bin/offgit" /opt/homebrew/bin/offgit /usr/local/bin/offgit; do',
        '  p=$(command -v "$c" 2>/dev/null || true)',
        '  if [ -n "$p" ] && [ -x "$p" ]; then echo "OFFGIT_CLIENT $p"; exit 0; fi',
        "done",
        'echo "OFFGIT_CLIENT none"',
    ]
    return "\n".join(lines) + "\n"


def ssh_argv(target: str, port: int | None, remote_command: str) -> list[str]:
    from offgit.transport import ssh_executable

    argv = [ssh_executable(), "-o", "ConnectTimeout=15", "-o", "ClearAllForwardings=yes"]
    if port is not None:
        argv += ["-p", str(port)]
    return [*argv, "--", target, remote_command]


def run_on_device(
    target: str, port: int | None, remote_command: str, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ssh_argv(target, port, remote_command),
            input=stdin,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise DeviceError(f"timed out talking to {target}") from exc


def read_host_key(path: str) -> PublicKey | None:
    try:
        return parse_public_key(Path(path).read_text(encoding="utf-8"))
    except (OSError, DeviceError):
        return None


@dataclass
class AddResult:
    name: str
    target: str
    fingerprint: str
    key: str  # created | existing
    authorized: str  # added | present
    known_hosts: str  # added | present | conflict | skipped
    client: str | None  # path of offgit on the device, or None
    configured: str  # ok | failed | skipped | not-installed
    configure_hint: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


def add_device(
    target: str,
    *,
    name: str | None = None,
    port: int | None = None,
    server_host: str | None = None,
    server_port: int | None = None,
    service_user: str = SERVICE_USER,
    authorized_keys: Path | None = None,
    server_binary: str | None = None,
    host_key_file: str = DEFAULT_HOST_KEY,
    configure: bool = True,
) -> AddResult:
    _user, host = parse_target(target)
    label = validate_label(name) if name else default_label(host)
    if port is not None and not 1 <= port <= 65535:
        raise DeviceError("invalid --port")
    server_host = server_host or socket.gethostname().split(".")[0]
    if not _HOST_RE.match(server_host):
        raise DeviceError(f"invalid --server-host {server_host!r}")
    binary = server_binary or installed_binary()
    env_cfg = os.environ.get("OFFGIT_SERVER_CONFIG")
    command = forced_command(binary, env_cfg)
    keys_path = authorized_keys or default_authorized_keys(service_user)

    host_key = read_host_key(host_key_file)
    pattern = known_line = None
    if host_key is not None:
        pattern = server_host if server_port in (None, 22) else f"[{server_host}]:{server_port}"
        known_line = f"{pattern} {host_key.keytype} {host_key.blob}"

    proc = run_on_device(target, port, "sh -s", device_script(label, known_line, pattern))
    markers: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if line.startswith("OFFGIT_"):
            k, _, v = line.partition(" ")
            markers[k] = v.strip()
    if proc.returncode != 0 or "OFFGIT_PUBKEY" not in markers:
        err = proc.stderr.strip().splitlines()
        raise DeviceError(
            f"could not prepare {target} over SSH (exit {proc.returncode})"
            + (f": {err[-1]}" if err else "")
        )
    key = parse_public_key(markers["OFFGIT_PUBKEY"])
    authorized = run_keys_op(
        "add", keys_path, service_user, binary, label=label, key=key, command=command
    )

    client = markers.get("OFFGIT_CLIENT")
    client = client if client and client != "none" and _SAFE_PATH_RE.match(client) else None
    cfg_args = ["configure", "--host", server_host, "--user", service_user,
                "--identity", DEVICE_KEY, "--device-name", label]  # fmt: skip
    if server_port not in (None, 22):
        cfg_args += ["--port", str(server_port)]
    hint = "offgit " + " ".join(shlex.quote(a) for a in cfg_args)
    configured, detail = "skipped", ""
    if configure and client:
        remote = " ".join(shlex.quote(a) for a in [client, *cfg_args])
        res = run_on_device(target, port, remote)
        configured = "ok" if res.returncode == 0 else "failed"
        if res.returncode != 0:
            lines = (res.stderr or res.stdout).strip().splitlines()
            detail = lines[-1] if lines else f"exit {res.returncode}"
    elif configure:
        configured = "not-installed"
    return AddResult(
        name=label,
        target=target,
        fingerprint=key.fingerprint,
        key=markers.get("OFFGIT_KEY", "existing"),
        authorized=str(authorized),
        known_hosts=markers.get("OFFGIT_KNOWN_HOSTS", "skipped"),
        client=client,
        configured=configured,
        configure_hint=hint,
        detail=detail,
    )
