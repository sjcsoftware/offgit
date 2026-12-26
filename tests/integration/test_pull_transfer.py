"""Slow, stalled and interrupted downloads over real pipes, and the live progress line.

``slow_ssh`` puts a proxy between the client and the real ``offgitd rpc``: per operation it
passes the response through, trickles it, stops halfway, stays silent or drops the connection.
"""

from __future__ import annotations

import json
import os
import pty
import resource
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from conftest import Terminal, client_config, offgit_bin
from offgit.client import Context, cmd_init, cmd_pull, download_blobs, open_context
from offgit.config import save_config
from offgit.errors import EXIT_CONNECTIVITY
from offgit.hashing import sha256_hex
from offgit.progress import Progress
from offgit.transport import StallError, TransportError

FILES = {
    "AGENTS.md": os.urandom(30_000),
    "PLAN.md": os.urandom(50_000),
    "docs/copy.md": b"",  # filled below: same content as PLAN.md
    "docs/empty.md": b"",
}
FILES["docs/copy.md"] = FILES["PLAN.md"]
UNIQUE_BYTES = 80_000
FIRST_BYTE, STALL = 3, 1


class Recorder(Progress):
    def __init__(self) -> None:
        self.statuses: list[str] = []
        self.total = -1
        self.points: list[int] = []  # bytes done after each event

    def status(self, text: str) -> None:
        self.statuses.append(text)

    def start(self, total: int, done: int) -> None:
        self.total = total
        self.points.append(done)

    def received(self, n: int) -> None:
        assert n > 0
        self.points.append(self.points[-1] + n)


@pytest.fixture
def slow_ssh(tmp_path: Path, server, monkeypatch) -> Callable[..., Path]:  # type: ignore[no-untyped-def]
    """Returns ``plan(operation=[mode, arg], ...)``; unnamed operations pass through."""
    plan_file = tmp_path / "plan.json"
    plan_file.write_text("{}")
    script = tmp_path / "slow-ssh"
    script.write_text(
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, os, subprocess, sys, time
            request = sys.stdin.buffer.read()
            op = json.loads(request.split(b"\\n", 1)[0])["operation"]
            with open({str(plan_file)!r}) as fh:
                mode, arg = json.load(fh).get(op, ["pass", 0])
            with open({str(tmp_path / "ops.log")!r}, "a") as fh:
                fh.write(op + "\\n")
            if mode == "silent":
                time.sleep(60)
            env = dict(os.environ, OFFGIT_SERVER_CONFIG={str(server.config_path)!r})
            out = subprocess.run(
                [sys.executable, "-m", "offgit.server.cli", "rpc"],
                input=request, stdout=subprocess.PIPE, env=env,
            ).stdout
            def send(data):
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()
            if mode == "trickle":  # spread over ``arg`` seconds
                step = len(out) // 40 + 1
                for i in range(0, len(out), step):
                    send(out[i : i + step])
                    time.sleep(arg / 40)
            elif mode in ("stop", "drop"):  # after ``arg`` bytes
                send(out[:arg])
                if mode == "stop":
                    time.sleep(60)
                sys.stderr.write("Connection reset by peer\\n")
                sys.exit(255)
            else:
                send(out)
            """
        )
    )
    script.chmod(0o755)
    monkeypatch.setenv("OFFGIT_SSH", str(script))

    def plan(**ops: list[object]) -> Path:
        plan_file.write_text(json.dumps(ops))
        (tmp_path / "ops.log").write_text("")
        return tmp_path / "ops.log"

    return plan


@pytest.fixture
def clone(make_repo, ctx_for) -> Path:  # type: ignore[no-untyped-def]
    a = make_repo("a", files=FILES)
    cmd_init(ctx_for(a), sorted(FILES))
    return make_repo("b")


def ssh_ctx(repo: Path) -> tuple[Context, Recorder]:
    cfg = client_config()
    assert cfg.server is not None
    cfg.server.operation_timeout = FIRST_BYTE
    cfg.server.stall_timeout = STALL
    ctx = open_context(cfg, cwd=str(repo))
    ctx.progress = rec = Recorder()
    return ctx, rec


def assert_pulled(repo: Path) -> None:
    for rel, data in FILES.items():
        assert (repo / rel).read_bytes() == data


@pytest.mark.parametrize("op", ["manifest", "blob_get"])
def test_slow_trickle_outlasts_every_timeout(clone, slow_ssh, op) -> None:  # type: ignore[no-untyped-def]
    slow_ssh(**{op: ["trickle", FIRST_BYTE + 1.5]})
    ctx, rec = ssh_ctx(clone)
    began = time.monotonic()
    cmd_pull(ctx)
    assert time.monotonic() - began > FIRST_BYTE + STALL
    assert_pulled(clone)
    assert rec.total == UNIQUE_BYTES  # identical blobs are counted and sent once
    assert rec.points == sorted(rec.points) and rec.points[-1] == rec.total
    if op == "blob_get":
        assert len(rec.points) > 10  # reported while arriving, not per file
    assert rec.statuses[0] == "Connecting…" and rec.statuses[-1] == "Writing files…"


def test_stall_in_manifest(clone, slow_ssh) -> None:  # type: ignore[no-untyped-def]
    slow_ssh(manifest=["stop", 200])
    began = time.monotonic()
    with pytest.raises(StallError) as ei:
        cmd_pull(ssh_ctx(clone)[0])
    assert time.monotonic() - began < FIRST_BYTE + STALL + 3
    assert "no data received for 1s from testpi" in ei.value.message
    assert ei.value.code == "timeout" and ei.value.exit_code == EXIT_CONNECTIVITY
    assert "resumes" not in (ei.value.hint or "")  # nothing to resume here


def test_stall_in_download_then_resume(clone, slow_ssh) -> None:  # type: ignore[no-untyped-def]
    log = slow_ssh(blob_get=["stop", 45_000])
    ctx, rec = ssh_ctx(clone)
    with pytest.raises(StallError) as ei:
        cmd_pull(ctx)
    assert "no data received for 1s from testpi" in ei.value.message
    assert "resumes" in (ei.value.hint or "")
    assert log.read_text().split().count("blob_get") == 1  # no silent second wait
    got = rec.points[-1]
    assert 40_000 < got < 45_000
    assert not (clone / "AGENTS.md").exists() and not (clone / "PLAN.md").exists()

    slow_ssh()
    ctx, rec = ssh_ctx(clone)
    cmd_pull(ctx)
    assert rec.points[0] == got and rec.points[-1] == rec.total == UNIQUE_BYTES
    assert ctx.rpc.bytes_received < UNIQUE_BYTES  # only the rest was sent
    assert_pulled(clone)


@pytest.mark.parametrize("op", ["manifest", "blob_get"])
def test_no_first_byte(clone, slow_ssh, op) -> None:  # type: ignore[no-untyped-def]
    log = slow_ssh(**{op: ["silent", 0]})
    began = time.monotonic()
    with pytest.raises(StallError) as ei:
        cmd_pull(ssh_ctx(clone)[0])
    assert FIRST_BYTE <= time.monotonic() - began < FIRST_BYTE * 3 + 3
    assert f"no response within {FIRST_BYTE}s from testpi" in ei.value.message
    assert log.read_text().split().count(op) == 1


def test_dropped_connection_is_retried_visibly(clone, slow_ssh) -> None:  # type: ignore[no-untyped-def]
    log = slow_ssh(blob_get=["drop", 20_000])
    ctx, rec = ssh_ctx(clone)
    with pytest.raises(TransportError) as ei:
        cmd_pull(ctx)
    assert "Connection reset by peer" in ei.value.message and "resumes" in (ei.value.hint or "")
    assert log.read_text().split().count("blob_get") == 3
    assert [s for s in rec.statuses if "retrying" in s] == [
        "Connection lost; retrying (2/3)…",
        "Connection lost; retrying (3/3)…",
    ]
    assert rec.points == sorted(rec.points) and rec.points[-1] < rec.total
    slow_ssh()
    cmd_pull(ssh_ctx(clone)[0])
    assert_pulled(clone)


def test_many_small_files_need_few_open_files(clone, ctx_for, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    ctx = ctx_for(clone)
    blobs = {sha256_hex(data): data for data in (f"file {i}".encode() for i in range(450))}

    def fake(project, wanted, sink):  # type: ignore[no-untyped-def]
        for b in wanted:
            sink(b["sha256"], blobs[b["sha256"]])
        return []

    monkeypatch.setattr(ctx.rpc, "download", fake)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (128, hard))
    try:
        out = download_blobs(ctx, {sha: len(data) for sha, data in blobs.items()})
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert {p.read_bytes() for p in out.values()} == set(blobs.values())


# ---------------------------------------------------------------------------
# the CLI on a terminal


def run_on_tty(cwd: Path, *args: str, stdout_tty: bool = False) -> tuple[int, str, str]:
    """Run offgit with stderr on a pseudo-terminal; returns (exit code, stdout, terminal)."""
    master, slave = pty.openpty()
    env = dict(os.environ, TERM="xterm-256color", COLUMNS="100", LINES="30")
    proc = subprocess.Popen(
        [*offgit_bin(), *args],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=slave,
        env=env,
    )
    os.close(slave)
    seen = bytearray()

    def drain() -> None:
        try:
            while data := os.read(master, 65536):
                seen.extend(data)
        except OSError:
            pass  # Linux reports EIO when the other side is closed

    reader = threading.Thread(target=drain)
    reader.start()
    out, _ = proc.communicate(timeout=60)
    reader.join(timeout=10)
    os.close(master)
    return proc.returncode, out.decode(), seen.decode()


def test_progress_line_on_a_terminal(clone, slow_ssh) -> None:  # type: ignore[no-untyped-def]
    save_config(client_config())
    slow_ssh(blob_get=["trickle", 1.5])
    code, out, term = run_on_tty(clone, "pull", "--no-color")
    assert code == 0
    assert "Pulling  Connecting…" in term and "Writing files…" in term
    assert "80.0 kB" in term and "ETA" in term and "━" in term
    assert "\x1b[3" not in term  # cursor movement only, no colors
    after = term.rsplit("Writing files…", 1)[1]
    assert "\x1b[2K" in after and "\x1b[?25h" in after  # line erased, cursor back
    assert "Pulled 4 files" in out and "\x1b[" not in out
    assert_pulled(clone)


def test_ctrl_c_on_a_dead_link(clone, slow_ssh) -> None:  # type: ignore[no-untyped-def]
    save_config(client_config())
    slow_ssh(blob_get=["stop", 45_000])
    term = Terminal(clone, "pull")
    term.expect("ETA")
    began = time.monotonic()
    term.send("\x03")
    term.expect("Interrupted")
    assert term.close() == 130 and time.monotonic() - began < 5
    assert any((clone / ".git/offgit/staging").glob("*.part"))  # the next pull resumes
    slow_ssh()
    cmd_pull(ssh_ctx(clone)[0])
    assert_pulled(clone)


@pytest.mark.parametrize("flag", ["--json", "--quiet"])
def test_no_progress_when_asked_for_none(clone, slow_ssh, flag) -> None:  # type: ignore[no-untyped-def]
    save_config(client_config())
    slow_ssh(blob_get=["trickle", 0.5])
    code, out, term = run_on_tty(clone, "pull", flag)
    assert code == 0 and term == "" and "\x1b[" not in out
    if flag == "--json":
        assert json.loads(out)["fully_synchronized"] is True


def test_no_progress_without_a_terminal(clone, slow_ssh) -> None:  # type: ignore[no-untyped-def]
    save_config(client_config())
    slow_ssh(blob_get=["trickle", 0.5])
    proc = subprocess.run(
        [*offgit_bin(), "sync"], cwd=clone, capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0 and proc.stderr == "" and "\x1b[" not in proc.stdout
