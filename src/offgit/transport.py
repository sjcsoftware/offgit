"""Client transports and the RPC call wrapper.

``SSHTransport`` runs ``ssh`` with an argv list (never a shell), strict host-key
checking, BatchMode, no TTY and no forwarding, and a *fixed* remote command.
Stdout/stderr are read concurrently with hard byte caps.

Mutations have an overall timeout.  Everything that only *receives* data (read
requests, downloads) has two limits instead: ``timeout`` for the first byte of the
response, and ``stall`` for silence after it.  Any received byte restarts the stall
timer, so a slow link is never cut off by a wall clock.

File contents travel over a *stream* (:meth:`Transport.open_stream`): one ssh session
per batch.  Uploads tolerate long silences, because the server may be hashing.

``LocalTransport`` runs the real RPC handler in-process with the same framing;
it exists for tests and is never selected by configuration.
"""

from __future__ import annotations

import contextlib
import math
import os
import shutil
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from typing import IO, Any, Protocol

from offgit import __version__, sizes
from offgit.config import DEFAULT_OPERATION_TIMEOUT, DEFAULT_STALL_TIMEOUT, ServerConfig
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
    READ_OPERATIONS,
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
    "insufficient_space": EXIT_USAGE,
    "blob_missing": EXIT_USAGE,
    "blob_pruned": EXIT_USAGE,
    "client_too_old": EXIT_USAGE,
    "unsupported_version": EXIT_USAGE,
    "upload_offset_mismatch": EXIT_CONFLICT,
}

_REMOTE_HINTS = {
    "unsupported_version": "The server runs an older offgit. Upgrade it first "
    "(on the server: offgitd update, or reinstall with deploy/install-server.sh), "
    "then run 'offgitd migrate --yes'.",
    "client_too_old": "Upgrade this offgit client: pipx upgrade offgit",
    "blob_missing": "Re-run the command; offgit uploads the content again.",
    "upload_offset_mismatch": "Re-run the command; the upload resumes from the server's copy.",
}


class RemoteError(OffgitError):
    """Structured error returned by the server; the request definitely did not commit."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(
            f"server: {message}", code=code, details=details or {}, hint=_REMOTE_HINTS.get(code)
        )
        self.exit_code = _REMOTE_EXIT.get(code, EXIT_CONNECTIVITY)


class StallError(TransportError):
    """The server sent nothing for too long; retrying at once would only wait again."""

    default_code = "timeout"


def _silence_error(
    what: str, *, first_byte: bool, seconds: float, hint: str = "Re-run the command"
) -> StallError:
    return StallError(
        f"no response within {seconds:g}s from {what}"
        if first_byte
        else f"no data received for {seconds:g}s from {what}",
        maybe_sent=True,
        hint=hint,
        details={"phase": "first_byte" if first_byte else "stalled", "seconds": seconds},
    )


RESUME_HINT = "Re-run the command; the download resumes where it stopped"


class StreamChannel(Protocol):
    """A bidirectional byte stream to one server process (one request)."""

    def write(self, data: bytes) -> None: ...

    def close_input(self) -> None: ...

    def readline(self, limit: int) -> bytes: ...

    def read(self, n: int) -> bytes:
        """Up to ``n`` bytes, as soon as any are available (``b""`` at the end)."""
        ...

    def close(self) -> None: ...

    def abort(self) -> None:
        """Close without waiting for the other side."""
        ...


class Transport(Protocol):
    def call(self, payload: bytes, *, timeout: float, stall: float | None = None) -> bytes: ...

    def open_stream(self, *, timeout: float, stall: float | None = None) -> StreamChannel: ...

    def describe(self) -> str: ...


class _Watchdog:
    """Calls ``expire`` when no progress was reported for ``timeout`` seconds."""

    def __init__(self, timeout: float, expire: Callable[[], None]) -> None:
        self.timeout = timeout
        self.expire = expire
        self.last = time.monotonic()
        self.expired = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def touch(self) -> None:
        self.last = time.monotonic()

    def pause(self) -> None:
        """Stop counting: we are busy ourselves, not waiting for the other side."""
        self.last = math.inf

    def _run(self) -> None:
        while not self._stop.wait(min(1.0, self.timeout / 4)):
            if time.monotonic() - self.last > self.timeout:
                self.expired = True
                self.expire()
                return

    def stop(self) -> None:
        self._stop.set()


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

    def call(self, payload: bytes, *, timeout: float, stall: float | None = None) -> bytes:
        return run_bounded(self.argv(), payload, timeout=timeout, stall=stall, what=self.describe())

    def open_stream(self, *, timeout: float, stall: float | None = None) -> StreamChannel:
        return SSHStream(self.argv(), timeout=timeout, stall=stall, what=self.describe())


class SSHStream:
    """One ssh session used as a raw byte stream, with an inactivity timeout.

    ``timeout`` limits any silence.  With ``stall`` (downloads) it only limits the wait
    for the first byte, and ``stall`` applies from then on.
    """

    def __init__(
        self, argv: list[str], *, timeout: float, what: str, stall: float | None = None
    ) -> None:
        self.what = what
        self.timeout = timeout
        self.stall = stall
        self.started = False  # the first byte arrived
        try:
            self.proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=65536,
                start_new_session=True,
            )
        except OSError as exc:
            raise TransportError(
                f"cannot start ssh: {exc.strerror}", maybe_sent=False, code="ssh_failed"
            ) from exc
        self.err: list[bytes] = []
        self._stderr = threading.Thread(target=self._read_stderr, daemon=True)
        self._stderr.start()
        self.watchdog = _Watchdog(timeout, self.proc.kill)

    def _read_stderr(self) -> None:
        total = 0
        assert self.proc.stderr is not None
        while chunk := self.proc.stderr.read(65536):
            total += len(chunk)
            if total <= MAX_STDERR_BYTES:
                self.err.append(chunk)

    def _check_timeout(self) -> None:
        if not self.watchdog.expired:
            return
        if self.stall is not None:
            raise _silence_error(
                self.what,
                first_byte=not self.started,
                seconds=self.watchdog.timeout,
                hint=RESUME_HINT,
            )
        raise TransportError(
            f"no progress for {self.timeout:.0f}s talking to {self.what}",
            maybe_sent=True,
            code="timeout",
        )

    def write(self, data: bytes) -> None:
        assert self.proc.stdin is not None
        try:
            self.proc.stdin.write(data)
        except (BrokenPipeError, ValueError):
            self._check_timeout()
            raise BrokenPipeError from None
        self.watchdog.touch()

    def close_input(self) -> None:
        assert self.proc.stdin is not None
        with contextlib.suppress(BrokenPipeError):
            self.proc.stdin.close()

    def _eof(self) -> None:
        self._check_timeout()
        try:
            code = self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            return
        if code != 0:
            self._stderr.join(timeout=1)
            text = b"".join(self.err).decode("utf-8", "replace").strip()
            first = text.splitlines()[-1] if text else ""
            raise TransportError(
                f"ssh to {self.what} failed (exit {code}){': ' + first[:300] if first else ''}",
                maybe_sent=code != 255,
                code="ssh_failed",
            )

    def _peek(self) -> bytes:
        """Wait for data without consuming it; every arrival counts as activity."""
        assert self.proc.stdout is not None
        # The timer runs only while we wait for the server, not while the caller is
        # busy with the previous chunk.
        self.watchdog.touch()
        data = self.proc.stdout.peek(1)  # type: ignore[attr-defined]
        if data and not self.started:
            self.started = True
            if self.stall is not None:
                self.watchdog.timeout = self.stall
        if self.stall is not None:
            self.watchdog.pause()
        else:
            self.watchdog.touch()
        return bytes(data)

    def readline(self, limit: int) -> bytes:
        assert self.proc.stdout is not None
        line = bytearray()
        while not line.endswith(b"\n"):
            data = self._peek()
            if not data:
                if not line:
                    self._eof()
                self._check_timeout()
                break
            end = data.find(b"\n")
            line += self.proc.stdout.read(end + 1 if end >= 0 else len(data))
            if len(line) > limit:
                raise TransportError(
                    f"{self.what} sent an oversized response",
                    maybe_sent=True,
                    code="protocol_error",
                )
        return bytes(line)

    def read(self, n: int) -> bytes:
        assert self.proc.stdout is not None
        if not self._peek():
            self._eof()
            return b""
        return self.proc.stdout.read1(n)  # type: ignore[attr-defined]

    def abort(self) -> None:
        self.proc.kill()
        self.close()

    def close(self) -> None:
        self.watchdog.stop()
        for stream in (self.proc.stdin, self.proc.stdout):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self._stderr.join(timeout=1)


def run_bounded(
    argv: list[str], payload: bytes, *, timeout: float, what: str, stall: float | None = None
) -> bytes:
    """Run one request.  ``timeout`` is a wall-clock limit for the whole exchange; with
    ``stall`` it only limits the wait for the first byte, and ``stall`` any silence after it.
    """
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
    last_data: list[float] = []  # when stdout last produced something

    def reader(stream: Any, sink: list[bytes], cap: int, label: str) -> None:
        total = 0
        while True:
            chunk = stream.read1(65536)
            if not chunk:
                break
            if label == "stdout":
                last_data[:] = [time.monotonic()]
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
    begin = time.monotonic()

    def deadline() -> float:
        if stall is not None and last_data:
            return last_data[0] + stall
        return begin + timeout

    while True:
        try:
            proc.wait(timeout=min(0.5, max(0.01, deadline() - time.monotonic())))
            break
        except subprocess.TimeoutExpired:
            if time.monotonic() < deadline():
                continue
        proc.kill()
        proc.wait()
        for t in threads:
            t.join(timeout=2)
        if stall is not None:
            raise _silence_error(
                what, first_byte=not last_data, seconds=stall if last_data else timeout
            )
        raise TransportError(
            f"timed out after {timeout:.0f}s talking to {what}",
            maybe_sent=True,
            code="timeout",
        )
    for t in threads:
        t.join(timeout=max(2.0 if stall is not None else 0.1, deadline() - time.monotonic()))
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

    def call(self, payload: bytes, *, timeout: float, stall: float | None = None) -> bytes:
        from offgit.server.rpc import handle_request_bytes

        doc = loads_strict(payload)
        self.calls.append(doc)
        if self.before_send:
            self.before_send(doc)
        resp = handle_request_bytes(payload, self.settings, store_factory=self.store_factory)
        if self.after_response:
            resp = self.after_response(doc, resp)
        return resp

    def open_stream(self, *, timeout: float, stall: float | None = None) -> StreamChannel:
        return LocalStream(self)


class LocalStream:
    """Pipes to a server thread running the real stream handler (tests only)."""

    def __init__(self, transport: LocalTransport) -> None:
        from offgit.server.rpc import serve_io

        self.transport = transport
        r1, w1 = os.pipe()
        r2, w2 = os.pipe()
        srv_in = os.fdopen(r1, "rb")
        srv_out = os.fdopen(w2, "wb")
        self._w: IO[bytes] = os.fdopen(w1, "wb")
        self._r = os.fdopen(r2, "rb")
        self._header = b""
        self._header_done = False

        def run() -> None:
            try:
                serve_io(srv_in, srv_out, transport.settings, store_factory=transport.store_factory)
            except Exception:  # noqa: S110  # pragma: no cover - surfaced as a broken stream
                pass
            finally:
                srv_in.close()
                with contextlib.suppress(OSError):
                    srv_out.close()

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()

    def write(self, data: bytes) -> None:
        if not self._header_done:
            self._header += data
            if b"\n" in self._header:
                self._header_done = True
                doc = loads_strict(self._header.split(b"\n", 1)[0])
                self.transport.calls.append(doc)
                if self.transport.before_send:
                    self.transport.before_send(doc)
        try:
            self._w.write(data)
        except (BrokenPipeError, ValueError):
            raise BrokenPipeError from None

    def close_input(self) -> None:
        with contextlib.suppress(BrokenPipeError):
            self._w.close()

    def readline(self, limit: int) -> bytes:
        return self._r.readline(limit + 1)

    def read(self, n: int) -> bytes:
        return self._r.read1(n)

    def close(self) -> None:
        for f in (self._w, self._r):
            with contextlib.suppress(OSError):
                f.close()
        self._thread.join(timeout=30)

    def abort(self) -> None:
        self.close()


# The server may go quiet for minutes inside an upload (re-hashing a large partial
# file before resuming it, fsyncing a huge one); dead links are still caught
# quickly by ssh's ServerAlive probes.
STREAM_IDLE_SECONDS = 1800.0


class RpcClient:
    def __init__(
        self,
        transport: Transport,
        *,
        device: str,
        timeout: float = float(DEFAULT_OPERATION_TIMEOUT),
        stall_timeout: float = float(DEFAULT_STALL_TIMEOUT),
    ) -> None:
        self.transport = transport
        self.device = device
        self.timeout = timeout
        self.stall_timeout = stall_timeout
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
        stall = self.stall_timeout if request["operation"] in READ_OPERATIONS else None
        raw = self.transport.call(payload, timeout=self.timeout, stall=stall)
        self.bytes_received += len(raw)
        return self._result(self._parse(raw, request["request_id"]))

    def _parse(self, raw: bytes, request_id: str) -> dict[str, Any]:
        try:
            doc = loads_strict(raw)
            validate_response_envelope(doc, request_id)
        except ProtocolError as exc:
            raise TransportError(
                f"invalid response from server: {exc.message}",
                maybe_sent=True,
                code="protocol_error",
            ) from exc
        return doc

    def _result(self, doc: dict[str, Any]) -> dict[str, Any]:
        if doc["server"] is not None:
            self.last_server = doc["server"]
        if not doc["ok"]:
            err = doc["error"]
            raise RemoteError(err["code"], str(err.get("message", "")), err.get("details") or {})
        return doc["result"]

    def call(self, operation: str, **fields: Any) -> dict[str, Any]:
        return self.send(self.build(operation, **fields))

    def upload(
        self,
        blobs: list[dict[str, Any]],
        source: Callable[[dict[str, Any]], Iterable[bytes]],
    ) -> dict[str, Any]:
        """``blob_put``: stream ``size - offset`` bytes of each blob from ``source(blob)``."""
        request = self.build("blob_put", blobs=blobs)
        header = dumps(request)
        channel = self.transport.open_stream(timeout=max(self.timeout, STREAM_IDLE_SECONDS))
        try:
            try:
                channel.write(header)
                self.bytes_sent += len(header)
                for b in blobs:
                    for chunk in source(b):
                        channel.write(chunk)
                        self.bytes_sent += len(chunk)
                channel.close_input()
            except BrokenPipeError:
                pass  # the server stopped reading; its response explains why
            raw = channel.readline(MAX_MESSAGE_BYTES)
            self.bytes_received += len(raw)
            if not raw:
                raise TransportError(
                    "connection closed during upload; re-run to resume", maybe_sent=True
                )
            return self._result(self._parse(raw, request["request_id"]))
        finally:
            channel.close()

    def download(
        self,
        project: dict[str, str],
        blobs: list[dict[str, Any]],
        sink: Callable[[str, bytes], None],
    ) -> list[dict[str, Any]]:
        """``blob_get``: feed each blob's bytes from its offset to ``sink(sha256, chunk)``."""
        request = self.build("blob_get", project=project, blobs=blobs)
        header = dumps(request)
        channel = self.transport.open_stream(timeout=self.timeout, stall=self.stall_timeout)
        try:
            try:
                channel.write(header)
                channel.close_input()
            except BrokenPipeError:
                pass
            self.bytes_sent += len(header)
            raw = channel.readline(MAX_MESSAGE_BYTES)
            self.bytes_received += len(raw)
            if not raw:
                raise TransportError("connection closed during download", maybe_sent=False)
            result = self._result(self._parse(raw, request["request_id"]))
            entries = result.get("blobs")
            if not isinstance(entries, list) or [
                (e.get("sha256"), e.get("offset")) for e in entries if isinstance(e, dict)
            ] != [(b["sha256"], b["offset"]) for b in blobs]:
                raise TransportError("server answered a different download", maybe_sent=False)
            for e in entries:
                size, length = e.get("size"), e.get("length")
                if (
                    not isinstance(size, int)
                    or not isinstance(length, int)
                    or length != size - e["offset"]
                    or length < 0
                ):
                    raise TransportError("server sent an invalid download header", maybe_sent=False)
                left = length
                while left:
                    chunk = channel.read(min(sizes.CHUNK_BYTES, left))
                    if not chunk:
                        raise TransportError(
                            "connection closed during download; re-run to resume",
                            maybe_sent=False,
                        )
                    self.bytes_received += len(chunk)
                    left -= len(chunk)
                    sink(e["sha256"], chunk)
        except BaseException:
            channel.abort()  # nothing more to learn from this session, and it may be stuck
            raise
        channel.close()
        return entries
