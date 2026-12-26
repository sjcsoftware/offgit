"""Shared fixtures: isolated HOME/config, real Git repos, a temp server store,
in-process transport, and a fake ``ssh`` executable that launches the real
``offgitd rpc`` subprocess."""

from __future__ import annotations

import fcntl
import os
import pty
import re
import select
import signal
import stat
import subprocess
import sys
import termios
import textwrap
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from offgit.client import Context, open_context
from offgit.config import Config, ServerConfig, save_config
from offgit.server.schema import init_store
from offgit.server.settings import ServerSettings
from offgit.transport import LocalTransport


@pytest.fixture(autouse=True)
def isolated_env(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("OFFGIT_CONFIG", str(home / ".config" / "offgit" / "config.toml"))
    gitcfg = home / "gitconfig"
    gitcfg.write_text(
        "[user]\n\tname = Test\n\temail = test@example.invalid\n[init]\n\tdefaultBranch = main\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitcfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("OFFGIT_SSH", raising=False)
    monkeypatch.delenv("OFFGIT_SERVER_CONFIG", raising=False)
    return home


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def make_repo(tmp_path: Path) -> Callable[..., Path]:
    def _make(
        name: str,
        remote: str | None = "https://github.com/reflopai/reflop.git",
        exclude: tuple[str, ...] = ("/AGENTS.md", "/PLAN.md", "/TASKS.md", "/BUGS.md", "/docs/"),
        files: dict[str, bytes] | None = None,
    ) -> Path:
        repo = tmp_path / name
        repo.mkdir(parents=True)
        git(repo, "init", "-q")
        if remote:
            git(repo, "remote", "add", "origin", remote)
        (repo / ".git" / "info").mkdir(exist_ok=True)
        (repo / ".git" / "info" / "exclude").write_text("\n".join(exclude) + "\n")
        (repo / "README.md").write_text("tracked\n")
        git(repo, "add", "-f", "README.md")
        git(repo, "commit", "-q", "-m", "init")
        for rel, data in (files or {}).items():
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        return repo

    return _make


@dataclass
class Server:
    settings: ServerSettings
    config_path: Path

    def transport(self, **kw) -> LocalTransport:  # type: ignore[no-untyped-def]
        return LocalTransport(self.settings, **kw)


@pytest.fixture
def server(tmp_path: Path) -> Server:
    data = tmp_path / "srv"
    data.mkdir(mode=0o700)
    settings = ServerSettings(data_dir=data, busy_timeout_ms=2000, lock_timeout_seconds=2)
    init_store(settings.store_path)
    cfg = tmp_path / "server.toml"
    cfg.write_text(f'data_dir = "{data}"\nbusy_timeout_ms = 2000\nlock_timeout_seconds = 2\n')
    return Server(settings=settings, config_path=cfg)


def client_config(device: str = "testdev") -> Config:
    return Config(server=ServerConfig(host="testpi", user="offgit"), device_name=device)


@pytest.fixture
def ctx_for(server: Server) -> Callable[..., Context]:
    def _ctx(
        repo: Path, transport: LocalTransport | None = None, device: str = "dev", **kw
    ) -> Context:  # type: ignore[no-untyped-def]
        return open_context(
            client_config(device), cwd=str(repo), transport=transport or server.transport(), **kw
        )

    return _ctx


@pytest.fixture
def fake_ssh(tmp_path: Path, server: Server, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fake ``ssh`` that validates argv and runs the real server RPC subprocess."""
    log = tmp_path / "ssh-argv.log"
    script = tmp_path / "bin" / "ssh"
    script.parent.mkdir()
    script.write_text(
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import os, sys
            argv = sys.argv[1:]
            with open({str(log)!r}, "a") as fh:
                fh.write("\\x1f".join(argv) + "\\n")
            required = ["BatchMode=yes", "StrictHostKeyChecking=yes", "-T"]
            for r in required:
                if r not in argv:
                    sys.stderr.write("fake-ssh: missing " + r + "\\n")
                    sys.exit(255)
            if "--" not in argv:
                sys.exit(255)
            rest = argv[argv.index("--") + 1:]
            if len(rest) != 2 or not rest[1].endswith(" rpc"):
                sys.stderr.write("fake-ssh: unexpected remote command\\n")
                sys.exit(255)
            if os.environ.get("FAKE_SSH_FAIL"):
                sys.stderr.write("ssh: connect to host testpi port 22: Connection refused\\n")
                sys.exit(255)
            env = dict(os.environ)
            env["OFFGIT_SERVER_CONFIG"] = {str(server.config_path)!r}
            os.execve({sys.executable!r}, [{sys.executable!r}, "-m", "offgit.server.cli", "rpc"], env)
            """
        )
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("OFFGIT_SSH", str(script))
    save_config(client_config())
    return log


@pytest.fixture
def chdir(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[Path], None]]:
    def _chdir(p: Path) -> None:
        monkeypatch.chdir(p)

    yield _chdir


def read(p: Path) -> bytes:
    return p.read_bytes()


def offgit_bin() -> list[str]:
    return [sys.executable, "-m", "offgit.cli"]


def run_offgit(
    cwd: Path, *args: str, env: dict[str, str] | None = None, input_text: str | None = None
) -> subprocess.CompletedProcess[str]:
    full_env = dict(os.environ)
    full_env.update(env or {})
    return subprocess.run(
        [*offgit_bin(), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=full_env,
        input=input_text,
        timeout=60,
        check=False,
    )


def write_offgitd(directory: Path) -> Path:
    """The same wrapper deploy/install-server.sh writes into the server venv."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "offgitd"
    path.write_text(
        f"#!{sys.executable}\nimport sys\nfrom offgit.server.cli import main\nsys.exit(main())\n"
    )
    path.chmod(0o755)
    return path


def _own_terminal() -> None:
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)  # so that Ctrl-C becomes a signal
    signal.signal(signal.SIGINT, signal.SIG_DFL)  # may be ignored by our parent


class Terminal:
    """offgit with all three streams on a pseudo-terminal."""

    def __init__(self, cwd: Path, *args: str) -> None:
        self.master, slave = pty.openpty()
        env = dict(os.environ, TERM="xterm-256color", COLUMNS="100", LINES="40")
        self.proc = subprocess.Popen(
            [*offgit_bin(), *args], cwd=cwd, stdin=slave, stdout=slave, stderr=slave, env=env,
            start_new_session=True,
            preexec_fn=_own_terminal,  # noqa: PLW1509 - no threads here
        )  # fmt: skip
        os.close(slave)
        self.text = ""

    def expect(self, wanted: str) -> None:
        end = time.monotonic() + 15
        while wanted not in self.text:
            assert time.monotonic() < end, self.text
            if select.select([self.master], [], [], 0.5)[0]:
                try:
                    raw = os.read(self.master, 65536).decode()
                except OSError:
                    raw = ""
                assert raw, f"ended without {wanted!r}: {self.text}"
                self.text += re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", raw)

    def send(self, line: str) -> None:
        self.text = ""
        os.write(self.master, line.encode())

    def close(self) -> int:
        code = self.proc.wait(timeout=30)
        os.close(self.master)
        return code
