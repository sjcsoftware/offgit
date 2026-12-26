"""Real CLI invocations through a fake ``ssh`` that launches the real server subprocess."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from conftest import git, run_offgit
from offgit.config import config_path


def jrun(cwd: Path, *args: str, **kw):  # type: ignore[no-untyped-def]
    proc = run_offgit(cwd, *args, "--json", **kw)
    doc = json.loads(proc.stdout)  # exactly one JSON document
    assert "\x1b[" not in proc.stdout
    return proc, doc


@pytest.fixture
def ws(make_repo, fake_ssh):  # type: ignore[no-untyped-def]
    return make_repo(
        "ws/reflop",
        files={"AGENTS.md": b"agents\n", "PLAN.md": b"plan\n", "TASKS.md": b"tasks\n"},
    )


def test_init_multiple_values_after_one_flag(ws, fake_ssh) -> None:  # type: ignore[no-untyped-def]
    proc = run_offgit(ws, "init", "-f", "AGENTS.md", "PLAN.md", "TASKS.md")
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout
    assert "Repository: github.com/reflopai/reflop" in out
    assert "Server: testpi (SSH)" in out
    for name in ("AGENTS.md", "PLAN.md", "TASKS.md"):
        assert f"✓ {name}" in out and "uploaded" in out
    assert "Registered 3 files · revision 1" in out
    argv = fake_ssh.read_text().splitlines()[-1].split("\x1f")
    assert argv[-3:] == ["--", "testpi", "/opt/offgit/venv/bin/offgitd rpc"]
    assert "-l" in argv and argv[argv.index("-l") + 1] == "offgit"
    for opt in (
        "BatchMode=yes",
        "StrictHostKeyChecking=yes",
        "ForwardAgent=no",
        "ClearAllForwardings=yes",
    ):
        assert opt in argv


def test_init_repeated_flag_form(ws) -> None:  # type: ignore[no-untyped-def]
    proc = run_offgit(ws, "init", "-f", "AGENTS.md", "-f", "PLAN.md")
    assert proc.returncode == 0, proc.stderr
    assert "Registered 2 files" in proc.stdout


def test_init_directories_and_files(ws) -> None:  # type: ignore[no-untyped-def]
    for rel in ("docs/a.md", "docs/deep/b.md"):
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text(rel)
    proc = run_offgit(ws, "init", "-f", "AGENTS.md", "PLAN.md", "--dir", "docs")
    assert proc.returncode == 2
    assert "ambiguous" in proc.stderr
    proc = run_offgit(ws, "init", "-r", "docs/", "-f", "AGENTS.md")
    assert proc.returncode == 0, proc.stderr
    assert "✓ docs/deep/b.md" in proc.stdout
    assert "Registered 3 files" in proc.stdout


def test_add_directories_and_files(ws) -> None:  # type: ignore[no-untyped-def]
    assert run_offgit(ws, "init", "-f", "AGENTS.md").returncode == 0
    for rel in ("docs/a.md", "docs/deep/b.md"):
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text(rel)
    proc = run_offgit(ws, "add", "-f", "PLAN.md", "TASKS.md", "--dir", "docs")
    assert proc.returncode == 2
    assert "ambiguous" in proc.stderr
    proc = run_offgit(ws, "add", "-r", "docs/", "-f", "PLAN.md")
    assert proc.returncode == 0, proc.stderr
    assert "✓ docs/deep/b.md" in proc.stdout
    assert "Added 3 files" in proc.stdout
    (ws / "docs" / "c.md").write_text("c")
    # With only -r, extra arguments are directories (as with init), so a file there is refused.
    proc, doc = jrun(ws, "add", "TASKS.md", "-r", "docs")
    assert proc.returncode == 2 and doc["error"]["code"] == "not_a_directory"
    proc, doc = jrun(ws, "add", "-r", "docs", "-f", "TASKS.md")
    assert proc.returncode == 0, proc.stderr
    assert sorted(f["path"] for f in doc["files"]) == ["TASKS.md", "docs/c.md"]
    assert sorted(doc["already_registered"]) == ["docs/a.md", "docs/deep/b.md"]


def test_noop_push_output_and_json(ws) -> None:  # type: ignore[no-untyped-def]
    run_offgit(ws, "init", "-f", "AGENTS.md", "PLAN.md", "TASKS.md")
    proc = run_offgit(ws, "push")
    assert proc.returncode == 0
    assert "– PLAN.md" in proc.stdout and "unchanged" in proc.stdout
    (ws / "AGENTS.md").write_text("agents 2\n")
    proc = run_offgit(ws, "push")
    assert "✓ AGENTS.md" in proc.stdout and "updated" in proc.stdout
    assert "Pushed 1 file · revision 1 → 2" in proc.stdout
    _, doc = jrun(ws, "status")
    assert doc["ok"] and doc["command"] == "status" and doc["server"]["revision"] == 2
    assert {f["path"]: f["state"] for f in doc["files"]} == dict.fromkeys(
        ("AGENTS.md", "PLAN.md", "TASKS.md"), "in_sync"
    )
    assert "agents 2" not in json.dumps(doc)  # never file contents


def test_exit_codes(ws, make_repo, tmp_path) -> None:  # type: ignore[no-untyped-def]
    # 2: subdirectory
    (ws / "sub").mkdir()
    proc, doc = jrun(ws / "sub", "status")
    assert proc.returncode == 2 and doc["error"]["code"] == "not_repository_root"
    # 2: not registered on server
    proc, doc = jrun(ws, "pull")
    assert proc.returncode == 2 and doc["error"]["code"] == "project_not_found"
    run_offgit(ws, "init", "-f", "AGENTS.md", "PLAN.md")
    # 3: unreachable server
    proc, doc = jrun(ws, "push", env={"FAKE_SSH_FAIL": "1"})
    assert proc.returncode == 3 and doc["error"]["code"] == "ssh_failed"
    # 4: conflict
    b = make_repo("b", remote="git@github.com:reflopai/reflop.git", files={"PLAN.md": b"other\n"})
    proc, doc = jrun(b, "pull")
    assert proc.returncode == 4 and doc["conflicts"][0]["path"] == "PLAN.md"
    # 2: usage errors from the argument parser
    assert run_offgit(ws, "restore", "PLAN.md").returncode == 2
    # 0: status reports dirty state as data
    proc, doc = jrun(b, "status")
    assert proc.returncode == 0 and not doc["fully_synchronized"]


def test_epoch_change_exit_5(ws, server) -> None:  # type: ignore[no-untyped-def]
    run_offgit(ws, "init", "-f", "AGENTS.md")
    import sqlite3

    conn = sqlite3.connect(server.settings.store_path)
    conn.execute(
        "UPDATE server_meta SET value='00000000-0000-4000-8000-000000000001' WHERE key='server_epoch'"
    )
    conn.commit()
    conn.close()
    proc, doc = jrun(ws, "push")
    assert proc.returncode == 5 and doc["error"]["code"] == "server_epoch_changed"
    proc, doc = jrun(ws, "rebaseline")
    assert proc.returncode == 2 and doc["error"]["code"] == "confirmation_required"
    proc, doc = jrun(ws, "rebaseline", "--yes")
    assert proc.returncode == 0


def test_noninteractive_confirmation(ws) -> None:  # type: ignore[no-untyped-def]
    run_offgit(ws, "init", "-f", "AGENTS.md", "PLAN.md")
    proc = run_offgit(ws, "remove", "PLAN.md")
    assert proc.returncode == 2 and "--yes" in proc.stderr
    proc = run_offgit(ws, "remove", "PLAN.md", "--yes")
    assert proc.returncode == 0 and (ws / "PLAN.md").exists()


def test_no_color_and_redirected_output(ws) -> None:  # type: ignore[no-untyped-def]
    run_offgit(ws, "init", "-f", "AGENTS.md")
    for env in ({"NO_COLOR": "1"}, {"FORCE_COLOR": "1", "NO_COLOR": "1"}, {}):
        proc = run_offgit(ws, "status", env=env)
        assert "\x1b[" not in proc.stdout + proc.stderr
    proc = run_offgit(ws, "status", "--no-color")
    assert "\x1b[" not in proc.stdout


def test_credentials_never_logged(make_repo, fake_ssh) -> None:  # type: ignore[no-untyped-def]
    repo = make_repo(
        "r",
        remote="https://alice:ghp_SECRETTOKEN@github.com/reflopai/reflop.git",
        files={"AGENTS.md": b"x"},
    )
    outs = []
    for args in (("init", "-f", "AGENTS.md"), ("status", "-v"), ("doctor",), ("push", "--json")):
        p = run_offgit(repo, *args)
        outs.append(p.stdout + p.stderr)
    blob = "\n".join(outs) + fake_ssh.read_text()
    assert "SECRETTOKEN" not in blob and "alice" not in blob
    state = (repo / ".git/offgit/state.json").read_text()
    assert "SECRETTOKEN" not in state


def test_configure(tmp_path, fake_ssh, server) -> None:  # type: ignore[no-untyped-def]
    cfg = config_path()
    original = cfg.read_text()
    p = run_offgit(
        tmp_path, "configure", "--host", "testpi", "--user", "offgit", env={"FAKE_SSH_FAIL": "1"}
    )
    assert p.returncode == 3
    assert cfg.read_text() == original  # failed check does not overwrite
    p = run_offgit(tmp_path, "configure", "--host", "-oProxyCommand=evil", "--no-check")
    assert p.returncode == 2
    p = run_offgit(
        tmp_path, "configure", "--host", "testpi", "--user", "offgit", "--port", "2222",
        "--host-alias", "github-work=github.com",
    )  # fmt: skip
    assert p.returncode == 0, p.stderr
    assert stat.S_IMODE(os.stat(cfg).st_mode) == 0o600
    text = cfg.read_text()
    assert "port = 2222" in text and '"github-work" = "github.com"' in text
    argv = fake_ssh.read_text().splitlines()[-1].split("\x1f")
    assert "-p" in argv and argv[argv.index("-p") + 1] == "2222"


def test_configure_stall_timeout(tmp_path, fake_ssh) -> None:  # type: ignore[no-untyped-def]
    base = ("configure", "--host", "testpi", "--no-check")
    assert run_offgit(tmp_path, *base, "--stall-timeout", "0").returncode == 2
    _, doc = jrun(tmp_path, *base, "--stall-timeout", "20")
    assert doc["config"]["server"]["stall_timeout"] == 20
    assert "stall_timeout = 20" in config_path().read_text()
    _, doc = jrun(tmp_path, *base)
    assert doc["config"]["server"]["stall_timeout"] == 60
    assert "stall_timeout" not in config_path().read_text()


def test_doctor_and_projects(ws) -> None:  # type: ignore[no-untyped-def]
    run_offgit(ws, "init", "-f", "AGENTS.md")
    proc, doc = jrun(ws, "doctor")
    assert proc.returncode == 0, doc
    checks = {c["check"]: c["ok"] for c in doc["checks"]}
    assert checks["server"] and checks["git"] and checks["ssh"]
    proc, doc = jrun(ws, "projects")
    assert [p["canonical_remote"] for p in doc["projects"]] == ["github.com/reflopai/reflop"]


def test_version_and_help(tmp_path) -> None:  # type: ignore[no-untyped-def]
    p = run_offgit(tmp_path, "--version")
    assert p.returncode == 0 and p.stdout.startswith("offgit ")
    p = run_offgit(tmp_path, "push", "--help")
    assert p.returncode == 0 and "--dry-run" in p.stdout


def test_diff_and_history_cli(ws, make_repo) -> None:  # type: ignore[no-untyped-def]
    run_offgit(ws, "init", "-f", "PLAN.md")
    (ws / "PLAN.md").write_text("plan\nlocal line\n")
    p = run_offgit(ws, "diff", "PLAN.md")
    assert p.returncode == 0 and "+local line" in p.stdout and "--- server:PLAN.md" in p.stdout
    p = run_offgit(ws, "history")
    assert p.returncode == 0 and "init" in p.stdout
    git(ws, "status")


def test_large_file_streams_over_ssh(ws, make_repo, server) -> None:  # type: ignore[no-untyped-def]
    big = os.urandom(20 * 1024 * 1024)  # over the 8 MiB inline limit: blob_put / blob_get
    (ws / "docs").mkdir()
    (ws / "docs" / "big.bin").write_bytes(big)
    proc = run_offgit(ws, "init", "-f", "AGENTS.md", "docs/big.bin")
    assert proc.returncode == 0, proc.stderr
    other = make_repo("ws2/reflop")
    proc = run_offgit(other, "pull")
    assert proc.returncode == 0, proc.stderr
    assert (other / "docs" / "big.bin").read_bytes() == big
    proc = run_offgit(other, "diff", "docs/big.bin")
    assert proc.returncode == 0, proc.stderr
