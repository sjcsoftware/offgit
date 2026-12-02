"""Client transports and the RPC call wrapper.

``SSHTransport`` runs ``ssh`` with an argv list (never a shell), strict host-key
checking, BatchMode, no TTY and no forwarding, and a *fixed* remote command.
Stdout/stderr are read concurrently with hard byte caps and an overall timeout.

``LocalTransport`` runs the real RPC handler in-process with the same framing;
it exists for tests and is never selected by configuration.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any, Protocol

from offgit import __version__
from offgit.config import ServerConfig
from offgit.errors import (
    EXIT_CONFLICT,
    EXIT_CONNECTIVITY,
    EXIT_PARTIAL,
    EXIT_USAGE,
    ConfigError,
    ConnectivityError,
    OffgitError,
    ProtocolError,
)
from offgit.protocol import (
    MAX_MESSAGE_BYTES,
    MAX_STDERR_BYTES,
    PROTOCOL_VERSION,
    dumps,
    loads_strict,
    validate_response_envelope,
)


class TransportError(ConnectivityError):
    """The request may or may not have reached the server (``maybe_sent``)."""

    default_code = "transport_error"

    def __init__(self, message: str, *, maybe_sent: bool, **kw: Any) -> None:
        super().__init__(message, **kw)
        self.maybe_sent = maybe_sent


_REMOTE_EXIT = {
    "project_not_found": EXIT_USAGE,
    "project_exists": EXIT_USAGE,
    "not_registered": EXIT_USAGE,
    "already_registered": EXIT_USAGE,
    "invalid_path": EXIT_USAGE,
    "path_collision": EXIT_USAGE,
    "limit_exceeded": EXIT_USAGE,
    "not_found": EXIT_USAGE,
    "revision_not_found": EXIT_USAGE,
    "revision_conflict": EXIT_CONFLICT,
    "revision_changed": EXIT_CONFLICT,
    "path_conflict": EXIT_CONFLICT,
    "epoch_mismatch": EXIT_PARTIAL,
    "request_id_reused": EXIT_PARTIAL,
}


class RemoteError(OffgitError):
    """Structured error returned by the server; the request definitely did not commit."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(f"server: {message}", code=code, details=details or {})
        self.exit_code = _REMOTE_EXIT.get(code, EXIT_CONNECTIVITY)


class Transport(Protocol):
    def call(self, payload: bytes, *, timeout: float) -> bytes: ...

    def describe(self) -> str: ...


def ssh_executable() -> str:
    override = os.environ.get("OFFGIT_SSH")
    if override:
        return override
    exe = shutil.which("ssh")
    if not exe:
        raise ConfigError("OpenSSH client 'ssh' not found on PATH", code="ssh_missing")
    return exe


class SSHTransport:
    def __init__(self, cfg: ServerConfig) -> None:
        cfg.validate()
        self.cfg = cfg

    def describe(self) -> str:
        return f"{self.cfg.host} (SSH)"

    def argv(self) -> list[str]:
        c = self.cfg
        argv = [
            ssh_executable(),
            "-T",
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes",
            "-o", f"ConnectTimeout={int(c.connect_timeout)}",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3",
            "-o", "ForwardAgent=no",
            "-o", "ForwardX11=no",
            "-o", "ClearAllForwardings=yes",
            "-o", "RequestTTY=no",
            "-o", "LogLevel=ERROR",
        ]  # fmt: skip
        if c.port is not None:
            argv += ["-p", str(int(c.port))]
        if c.identity_file is not None:
            argv += ["-i", os.path.expanduser(c.identity_file), "-o", "IdentitiesOnly=yes"]
        if c.user is not None:
            argv += ["-l", c.user]
        argv += ["--", c.host, c.remote_command]
        return argv

    def call(self, payload: bytes, *, timeout: float) -> bytes:
        return run_bounded(self.argv(), payload, timeout=timeout, what=self.describe())


def run_bounded(argv: list[str], payload: bytes, *, timeout: float, what: str) -> bytes:
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        raise TransportError(
            f"cannot start ssh: {exc.strerror}", maybe_sent=False, code="ssh_failed"
        ) from exc

    out: list[bytes] = []
    err: list[bytes] = []
    overflow: list[str] = []

    def reader(stream: Any, sink: list[bytes], cap: int, label: str) -> None:
        total = 0
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > cap:
                overflow.append(label)
                proc.kill()
                break
            sink.append(chunk)

    def writer() -> None:
        try:
            assert proc.stdin is not None
            proc.stdin.write(payload)
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                assert proc.stdin is not None
                proc.stdin.close()
            except OSError:
                pass

    threads = [
        threading.Thread(target=writer, daemon=True),
        threading.Thread(
            target=reader, args=(proc.stdout, out, MAX_MESSAGE_BYTES + 1, "stdout"), daemon=True
        ),
        threading.Thread(
            target=reader, args=(proc.stderr, err, MAX_STDERR_BYTES, "stderr"), daemon=True
        ),
    ]
    for t in threads:
        t.start()
    deadline = time.monotonic() + timeout
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        for t in threads:
            t.join(timeout=2)
        raise TransportError(
            f"timed out after {timeout:.0f}s talking to {what}",
            maybe_sent=True,
            code="timeout",
        ) from None
    for t in threads:
        t.join(timeout=max(0.1, deadline - time.monotonic()))
    if overflow:
        raise TransportError(
            f"{what} produced more {overflow[0]} than allowed",
            maybe_sent=True,
            code="protocol_error",
        )
    stderr_text = b"".join(err).decode("utf-8", "replace").strip()
    stdout = b"".join(out)
    if proc.returncode != 0 and not stdout:
        first = stderr_text.splitlines()[-1] if stderr_text else ""
        hint = None
        if proc.returncode == 255:
            hint = (
                "Check that the server is online and reachable (Tailscale), that its host key is "
                "in known_hosts, and that your SSH key is authorized. Run 'offgit doctor'."
            )
        raise TransportError(
            f"ssh to {what} failed (exit {proc.returncode}){': ' + first[:300] if first else ''}",
            maybe_sent=proc.returncode != 255,
            code="ssh_failed",
            hint=hint,
        )
    return stdout


class LocalTransport:
    """In-process transport running the real server handler (tests only)."""

    def __init__(
        self,
        settings: Any,
        *,
        store_factory: Callable[[Any], Any] | None = None,
        before_send: Callable[[dict[str, Any]], None] | None = None,
        after_response: Callable[[dict[str, Any], bytes], bytes] | None = None,
    ) -> None:
        self.settings = settings
        self.store_factory = store_factory
        self.before_send = before_send
        self.after_response = after_response
        self.calls: list[dict[str, Any]] = []

    def describe(self) -> str:
        return "local (in-process)"

    def call(self, payload: bytes, *, timeout: float) -> bytes:
        from offgit.server.rpc import handle_request_bytes

        doc = loads_strict(payload)
        self.calls.append(doc)
        if self.before_send:
            self.before_send(doc)
        resp = handle_request_bytes(payload, self.settings, store_factory=self.store_factory)
        if self.after_response:
            resp = self.after_response(doc, resp)
        return resp


class RpcClient:
    def __init__(self, transport: Transport, *, device: str, timeout: float = 120.0) -> None:
        self.transport = transport
        self.device = device
        self.timeout = timeout
        self.last_server: dict[str, Any] | None = None
        self.bytes_sent = 0
        self.bytes_received = 0

    def build(self, operation: str, request_id: str | None = None, **fields: Any) -> dict[str, Any]:
        return {
            "version": PROTOCOL_VERSION,
            "request_id": request_id or str(uuid.uuid4()),
            "operation": operation,
            "device": self.device,
            "client_version": __version__,
            **fields,
        }

    def send(self, request: dict[str, Any]) -> dict[str, Any]:
        payload = dumps(request)
        if len(payload) > MAX_MESSAGE_BYTES:
            raise ProtocolError("request exceeds the 64 MiB message cap", code="message_too_large")
        self.bytes_sent += len(payload)
        raw = self.transport.call(payload, timeout=self.timeout)
        self.bytes_received += len(raw)
        try:
            doc = loads_strict(raw)
            validate_response_envelope(doc, request["request_id"])
        except ProtocolError as exc:
            raise TransportError(
                f"invalid response from server: {exc.message}",
                maybe_sent=True,
                code="protocol_error",
            ) from exc
        if doc["server"] is not None:
            self.last_server = doc["server"]
        if not doc["ok"]:
            err = doc["error"]
            raise RemoteError(err["code"], str(err.get("message", "")), err.get("details") or {})
        return doc["result"]

    def call(self, operation: str, **fields: Any) -> dict[str, Any]:
        return self.send(self.build(operation, **fields))
