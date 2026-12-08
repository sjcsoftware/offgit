"""End-to-end client behavior against the real RPC handler and SQLite store."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from conftest import git
from offgit.client import (
    cmd_add,
    cmd_diff,
    cmd_history,
    cmd_init,
    cmd_pull,
    cmd_push,
    cmd_rebaseline,
    cmd_remove,
    cmd_restore,
    cmd_status,
    cmd_sync,
)
from offgit.errors import EXIT_CONFLICT, EXIT_USAGE, OffgitError, RecoveryRequired, UsageError
from offgit.local_state import LocalStore
from offgit.server.store import Store

SSH_REMOTE = "git@github.com:reflopai/reflop.git"


def states(report) -> dict[str, str]:  # type: ignore[no-untyped-def]
    return {i.path: i.data.get("state", i.message) for i in report.items}


def head(server) -> int:  # type: ignore[no-untyped-def]
    st = Store(server.settings)
    try:
        return st.conn.execute("SELECT MAX(revision) FROM projects").fetchone()[0] or 0
    finally:
        st.close()


def git_clean(repo: Path) -> bool:
    return git(repo, "status", "--porcelain", "--untracked-files=all") == ""


def ops(transport) -> list[str]:  # type: ignore[no-untyped-def]
    return [c["operation"] for c in transport.calls]


@pytest.fixture
def pair(make_repo, ctx_for):  # type: ignore[no-untyped-def]
    a = make_repo(
        "ws/reflop", files={"AGENTS.md": b"agents v1\n", "PLAN.md": b"plan v1\n", "TASKS.md": b""}
    )
    b = make_repo("mac/Developer/reflop-clone", remote=SSH_REMOTE)
    rep = cmd_init(ctx_for(a, device="ws"), ["AGENTS.md", "PLAN.md", "TASKS.md"])
    assert rep.data["revision"] == 1
    return a, b


def test_init_then_pull_on_second_clone(pair, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    a, b = pair
    assert not LocalStore(str(b / ".git")).state_path.exists()
    rep = cmd_pull(ctx_for(b, device="mac"))
    assert rep.exit_code == 0
    for name in ("AGENTS.md", "PLAN.md", "TASKS.md"):
        assert (b / name).read_bytes() == (a / name).read_bytes()
        assert not (b / name).is_symlink()
    assert git_clean(a) and git_clean(b)
    assert git(b, "ls-files") == "README.md\n"
    st = cmd_status(ctx_for(b))
    assert set(states(st).values()) == {"in_sync"}
    assert st.data["fully_synchronized"]


def test_init_refuses_existing_project_and_bad_files(pair, make_repo, ctx_for) -> None:  # type: ignore[no-untyped-def]
    a, b = pair
    (b / "AGENTS.md").write_text("x")
    with pytest.raises(UsageError) as ei:
        cmd_init(ctx_for(b), ["AGENTS.md"])
    assert ei.value.code == "project_exists"
    c = make_repo(
        "c",
        remote="https://github.com/other/proj.git",
        files={"README2.md": b"x", "AGENTS.md": b"y"},
    )
    with pytest.raises(OffgitError) as ei2:
        cmd_init(ctx_for(c), ["README2.md"])  # not ignored
    assert ei2.value.code == "unsafe_path"
    with pytest.raises(OffgitError) as ei3:
        cmd_init(ctx_for(c), ["README.md"])  # tracked
    assert ei3.value.code == "unsafe_path"
    with pytest.raises(UsageError):
        cmd_init(ctx_for(c), ["PLAN.md"])  # missing
    with pytest.raises(OffgitError):
        cmd_init(ctx_for(c), ["../escape.md"])
    assert not LocalStore(str(c / ".git")).state_path.exists()


def test_init_directory_registers_ignored_untracked_files(make_repo, ctx_for) -> None:  # type: ignore[no-untyped-def]
    a = make_repo(
        "a",
        files={
            "AGENTS.md": b"agents",
            "docs/a.md": b"a",
            "docs/sub/b.bin": b"\x00b",
            "docs/tracked.md": b"tracked",
            "notes/plain.md": b"not ignored",
        },
    )
    git(a, "add", "-f", "docs/tracked.md")
    git(a, "commit", "-q", "-m", "track one file inside an ignored dir")
    os.symlink("a.md", a / "docs" / "link.md")
    rep = cmd_init(ctx_for(a), ["AGENTS.md", "docs/a.md"], ["./docs/"])
    assert states(rep) == {
        "AGENTS.md": "uploaded",
        "docs/a.md": "uploaded",
        "docs/sub/b.bin": "uploaded",
        "docs/link.md": "skipped: not a regular file",
    }
    b = make_repo("b", remote=SSH_REMOTE)
    cmd_pull(ctx_for(b))
    assert (b / "docs" / "sub" / "b.bin").read_bytes() == b"\x00b"
    assert not (b / "docs" / "tracked.md").exists()
    assert not (b / "docs" / "link.md").exists()

    c = make_repo("c", remote="https://github.com/other/proj.git", files={"notes/x.md": b"x"})
    for dirs, code in (
        (["notes"], "no_ignored_files"),
        (["missing"], "dir_missing"),
        (["README.md"], "not_a_directory"),
    ):
        with pytest.raises(UsageError) as ei:
            cmd_init(ctx_for(c), [], dirs)
        assert ei.value.code == code
    with pytest.raises(OffgitError):
        cmd_init(ctx_for(c), [], ["../a"])
    assert not LocalStore(str(c / ".git")).state_path.exists()


def test_same_basename_different_remote_isolated(pair, make_repo, ctx_for) -> None:  # type: ignore[no-untyped-def]
    other = make_repo(
        "ws2/reflop", remote="https://github.com/someone/reflop.git", files={"AGENTS.md": b"other"}
    )
    with pytest.raises(UsageError):
        cmd_pull(ctx_for(other))
    cmd_init(ctx_for(other), ["AGENTS.md"])
    assert (other / "AGENTS.md").read_bytes() == b"other"
    b2 = make_repo("b2", remote=SSH_REMOTE)
    cmd_pull(ctx_for(b2))
    assert (b2 / "AGENTS.md").read_bytes() == b"agents v1\n"


def test_byte_exactness(make_repo, ctx_for) -> None:  # type: ignore[no-untyped-def]
    payloads = {
        "AGENTS.md": b"",
        "PLAN.md": b"line1\r\nline2\r\n",
        "TASKS.md": b"\xff\xfe\x00binary\x80",
        "docs/sp ace/ü.md": "unicode ✓\n".encode(),
    }
    a = make_repo("a", files=payloads)
    cmd_init(ctx_for(a), list(payloads))
    b = make_repo("b", remote=SSH_REMOTE)
    cmd_pull(ctx_for(b))
    for rel, data in payloads.items():
        assert (b / rel).read_bytes() == data


def test_unchanged_push_is_noop(pair, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    a, _ = pair
    t = server.transport()
    rep = cmd_push(ctx_for(a, transport=t))
    assert rep.exit_code == 0
    assert "push" not in ops(t)
    assert head(server) == 1
    rep = cmd_push(ctx_for(a, transport=t))
    assert head(server) == 1
    assert all(i.message == "unchanged" for i in rep.items)


def test_edit_cycle_between_devices(pair, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    a, b = pair
    cmd_pull(ctx_for(b))
    (a / "PLAN.md").write_bytes(b"plan v2\n")
    rep = cmd_push(ctx_for(a))
    assert rep.data["uploaded"] == ["PLAN.md"] and rep.data["revision"] == 2
    assert states(cmd_status(ctx_for(b)))["PLAN.md"] == "remote_ahead"
    cmd_pull(ctx_for(b))
    assert (b / "PLAN.md").read_bytes() == b"plan v2\n"
    (b / "PLAN.md").write_bytes(b"plan v3\n")
    cmd_push(ctx_for(b))
    cmd_pull(ctx_for(a))
    assert (a / "PLAN.md").read_bytes() == b"plan v3\n"
    assert head(server) == 3


def test_push_does_not_download_and_pull_does_not_upload(pair, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    a, b = pair
    cmd_pull(ctx_for(b))
    (a / "PLAN.md").write_bytes(b"remote change\n")
    cmd_push(ctx_for(a))
    (b / "AGENTS.md").write_bytes(b"local change\n")
    rep = cmd_push(ctx_for(b))
    assert rep.data["uploaded"] == ["AGENTS.md"]
    assert rep.data["skipped"] == ["PLAN.md"]
    assert not rep.data["fully_synchronized"] and rep.summary_style == "warn"
    assert (b / "PLAN.md").read_bytes() == b"plan v1\n"
    (b / "AGENTS.md").write_bytes(b"local change 2\n")
    rep = cmd_pull(ctx_for(b))
    assert rep.data["downloaded"] == ["PLAN.md"] and rep.data["skipped"] == ["AGENTS.md"]
    assert (b / "AGENTS.md").read_bytes() == b"local change 2\n"


def test_sync_disjoint_edits(pair, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    a, b = pair
    cmd_pull(ctx_for(b))
    (a / "PLAN.md").write_bytes(b"A edit\n")
    cmd_push(ctx_for(a))
    (b / "AGENTS.md").write_bytes(b"B edit\n")
    rep = cmd_sync(ctx_for(b))
    assert rep.exit_code == 0
    assert rep.data["uploaded"] == ["AGENTS.md"] and rep.data["downloaded"] == ["PLAN.md"]
    assert (b / "PLAN.md").read_bytes() == b"A edit\n"
    assert set(states(cmd_status(ctx_for(b))).values()) == {"in_sync"}
    cmd_sync(ctx_for(a))
    assert (a / "AGENTS.md").read_bytes() == b"B edit\n"


def test_same_file_conflict_blocks_everything(pair, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    a, b = pair
    cmd_pull(ctx_for(b))
    (a / "PLAN.md").write_bytes(b"A\n")
    (a / "TASKS.md").write_bytes(b"A tasks\n")
    cmd_push(ctx_for(a))
    (b / "PLAN.md").write_bytes(b"B\n")
    (b / "AGENTS.md").write_bytes(b"B agents\n")
    before = head(server)
    for fn in (cmd_push, cmd_pull, cmd_sync):
        rep = fn(ctx_for(b))
        assert rep.exit_code == EXIT_CONFLICT
        assert [s["path"] for s in rep.data["conflicts"]] == ["PLAN.md"]
    assert head(server) == before
    assert (b / "PLAN.md").read_bytes() == b"B\n"
    assert (b / "TASKS.md").read_bytes() == b""  # no partial download either


def test_first_use_with_unequal_existing_file_conflicts(pair, make_repo, ctx_for) -> None:  # type: ignore[no-untyped-def]
    c = make_repo(
        "c", remote=SSH_REMOTE, files={"PLAN.md": b"my own plan\n", "AGENTS.md": b"agents v1\n"}
    )
    rep = cmd_pull(ctx_for(c))
    assert rep.exit_code == EXIT_CONFLICT
    assert (c / "PLAN.md").read_bytes() == b"my own plan\n"
    assert not (c / "TASKS.md").exists()
    st = states(cmd_status(ctx_for(c)))
    assert st == {"AGENTS.md": "in_sync", "PLAN.md": "conflict", "TASKS.md": "missing"}


def test_status_diff_dryrun_never_change_state(pair, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    a, b = pair
    store = LocalStore(str(b / ".git"))
    cmd_status(ctx_for(b))
    cmd_diff(ctx_for(b), [])
    cmd_pull(ctx_for(b), dry_run=True)
    cmd_push(ctx_for(b), dry_run=True)
    cmd_sync(ctx_for(b), dry_run=True)
    assert not store.dir.exists()
    assert not (b / "PLAN.md").exists()
    cmd_pull(ctx_for(b))
    snapshot = store.state_path.read_bytes()
    (a / "PLAN.md").write_bytes(b"changed\n")
    cmd_push(ctx_for(a))
    (b / "AGENTS.md").write_bytes(b"local\n")
    for fn in (
        lambda c: cmd_pull(c, dry_run=True),
        lambda c: cmd_push(c, dry_run=True),
        cmd_status,
    ):
        fn(ctx_for(b))
    cmd_diff(ctx_for(b), ["PLAN.md"])
    assert store.state_path.read_bytes() == snapshot
    assert head(server) == 2


def test_diff_output(pair, ctx_for) -> None:  # type: ignore[no-untyped-def]
    a, b = pair
    cmd_pull(ctx_for(b))
    (b / "PLAN.md").write_bytes(b"plan v1\nmore\n")
    (b / "TASKS.md").write_bytes(b"\xff\x00")
    rep = cmd_diff(ctx_for(b), [])
    assert rep.text is not None and "+more" in rep.text and "--- server:PLAN.md" in rep.text
    assert "\xff" not in rep.text
    assert any("binary" in i.message for i in rep.items)


def test_missing_file_restored_not_deleted(pair, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    a, _ = pair
    (a / "PLAN.md").unlink()
    rep = cmd_push(ctx_for(a))
    assert rep.data["skipped"] == ["PLAN.md"] and head(server) == 1
    rep = cmd_pull(ctx_for(a))
    assert (a / "PLAN.md").read_bytes() == b"plan v1\n"
    assert rep.data["downloaded"] == ["PLAN.md"]


def test_add_remove_and_discovery(pair, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    a, b = pair
    cmd_pull(ctx_for(b))
    (a / "BUGS.md").write_bytes(b"bugs\n")
    rep = cmd_add(ctx_for(a), ["BUGS.md"])
    assert rep.data["revision"] == 2
    with pytest.raises(UsageError):
        cmd_add(ctx_for(a), ["BUGS.md"])
    rep = cmd_pull(ctx_for(b))
    assert (b / "BUGS.md").read_bytes() == b"bugs\n"
    with pytest.raises(UsageError) as ei:
        cmd_remove(ctx_for(a), ["BUGS.md"], yes=False, confirm=None)
    assert ei.value.code == "confirmation_required"
    rep = cmd_remove(ctx_for(a), ["BUGS.md"], yes=True, confirm=None)
    assert (a / "BUGS.md").exists()
    rep = cmd_pull(ctx_for(b))
    assert (b / "BUGS.md").read_bytes() == b"bugs\n"
    assert any("unregistered" in i.message for i in rep.items)
    assert "BUGS.md" not in json.loads(LocalStore(str(b / ".git")).state_path.read_text())["files"]
    st = Store(server.settings)
    try:
        hist = st.history(
            {"canonical_remote": "github.com/reflopai/reflop", "id": rep_pid(a, ctx_for)},
            "BUGS.md",
            10,
        )
    finally:
        st.close()
    assert [r["revision"] for r in hist["revisions"]] == [3, 2]
    # re-registration works and old content stays in history
    rep = cmd_add(ctx_for(a), ["BUGS.md"])
    assert rep.exit_code == 0


def test_add_directory_registers_only_new_ignored_files(pair, ctx_for) -> None:  # type: ignore[no-untyped-def]
    a, b = pair
    for rel, data in (("docs/a.md", b"a"), ("docs/sub/b.bin", b"\x00b"), ("BUGS.md", b"bugs")):
        (a / rel).parent.mkdir(parents=True, exist_ok=True)
        (a / rel).write_bytes(data)
    os.symlink("a.md", a / "docs" / "link.md")
    rep = cmd_add(ctx_for(a), ["BUGS.md", "docs/a.md"], ["./docs/"])
    assert states(rep) == {
        "BUGS.md": "registered",
        "docs/a.md": "registered",
        "docs/sub/b.bin": "registered",
        "docs/link.md": "skipped: not a regular file",
    }
    assert rep.data["revision"] == 2 and rep.data["already_registered"] == []

    # Re-running on the same directory adds only what is new; registered files are skipped.
    rep = cmd_add(ctx_for(a), [], ["docs"])
    assert rep.data["revision"] == 2 and "Nothing to add" in (rep.summary or "")
    assert sorted(rep.data["already_registered"]) == ["docs/a.md", "docs/sub/b.bin"]
    (a / "docs" / "sub" / "c.md").write_bytes(b"c")
    rep = cmd_add(ctx_for(a), [], ["docs"])
    assert states(rep) == {
        "docs/sub/c.md": "registered",
        "docs/link.md": "skipped: not a regular file",
    }
    assert rep.data["revision"] == 3 and "(2 already registered)" in (rep.summary or "")

    # An explicitly named file is still refused when it is already registered.
    with pytest.raises(UsageError) as ei:
        cmd_add(ctx_for(a), ["docs/a.md"], ["docs"])
    assert ei.value.code == "already_registered"
    for dirs, code in (
        ([], "no_files"),
        (["missing"], "dir_missing"),
        (["README.md"], "not_a_directory"),
    ):
        with pytest.raises(UsageError) as ei:
            cmd_add(ctx_for(a), [], dirs)
        assert ei.value.code == code
    (a / "notes").mkdir()
    (a / "notes" / "plain.md").write_bytes(b"not ignored")
    with pytest.raises(UsageError) as ei:
        cmd_add(ctx_for(a), [], ["notes"])
    assert ei.value.code == "no_ignored_files"

    cmd_pull(ctx_for(b))
    assert (b / "docs" / "sub" / "b.bin").read_bytes() == b"\x00b"
    assert (b / "docs" / "sub" / "c.md").read_bytes() == b"c"
    assert not (b / "docs" / "link.md").exists()


def rep_pid(repo, ctx_for) -> str:  # type: ignore[no-untyped-def]
    return ctx_for(repo).identity.project_id


def test_unregistered_modified_kept_and_reported(pair, ctx_for) -> None:  # type: ignore[no-untyped-def]
    a, b = pair
    cmd_pull(ctx_for(b))
    (b / "TASKS.md").write_bytes(b"b edits\n")
    cmd_remove(ctx_for(a), ["TASKS.md"], yes=True, confirm=None)
    assert states(cmd_status(ctx_for(b)))["TASKS.md"] == "unregistered_modified"
    rep = cmd_pull(ctx_for(b))
    assert (b / "TASKS.md").read_bytes() == b"b edits\n"
    assert any(i.style == "error" for i in rep.items if i.path == "TASKS.md")
    # explicit acknowledgement via remove clears the local entry
    cmd_remove(ctx_for(b), ["TASKS.md"], yes=True, confirm=None)
    assert "TASKS.md" not in states(cmd_status(ctx_for(b)))


def test_history_and_restore_creates_new_revision(pair, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    a, b = pair
    (a / "PLAN.md").write_bytes(b"v2\n")
    cmd_push(ctx_for(a))
    rep = cmd_history(ctx_for(a), "PLAN.md", 10)
    assert [r["revision"] for r in rep.data["revisions"]] == [2, 1]
    with pytest.raises(UsageError):
        cmd_restore(ctx_for(a), "PLAN.md", 1, yes=False, confirm=None)
    rep = cmd_restore(ctx_for(a), "PLAN.md", 1, yes=True, confirm=None)
    assert rep.data["revision"] == 3
    assert (a / "PLAN.md").read_bytes() == b"v2\n"  # local untouched
    assert states(cmd_status(ctx_for(a)))["PLAN.md"] == "remote_ahead"
    cmd_pull(ctx_for(a))
    assert (a / "PLAN.md").read_bytes() == b"plan v1\n"


def test_prefer_local_resolution(pair, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    a, b = pair
    cmd_pull(ctx_for(b))
    (a / "PLAN.md").write_bytes(b"A\n")
    cmd_push(ctx_for(a))
    (b / "PLAN.md").write_bytes(b"B\n")
    with pytest.raises(UsageError) as ei:
        cmd_push(ctx_for(b), prefer_local=["AGENTS.md"], yes=True)
    assert ei.value.code == "not_conflicted"
    with pytest.raises(UsageError) as ei:
        cmd_push(ctx_for(b), prefer_local=["PLAN.md"])
    assert ei.value.code == "confirmation_required"
    answered: list[str] = []
    with pytest.raises(UsageError):
        cmd_push(
            ctx_for(b), prefer_local=["PLAN.md"], confirm=lambda p: answered.append(p) or False
        )
    assert "PLAN.md" in answered[0]
    rep = cmd_push(ctx_for(b), prefer_local=["PLAN.md"], confirm=lambda p: True)
    assert rep.exit_code == 0 and rep.data["revision"] == 3
    hist = cmd_history(ctx_for(b), "PLAN.md", 10).data["revisions"]
    assert [r["revision"] for r in hist] == [3, 2, 1]  # A's version recoverable at r2
    cmd_pull(ctx_for(a))  # A: L == B(r2) and R changed -> download
    assert (a / "PLAN.md").read_bytes() == b"B\n"


def test_prefer_remote_resolution_keeps_recovery_copy(pair, ctx_for) -> None:  # type: ignore[no-untyped-def]
    a, b = pair
    cmd_pull(ctx_for(b))
    (a / "PLAN.md").write_bytes(b"A\n")
    cmd_push(ctx_for(a))
    (b / "PLAN.md").write_bytes(b"B local precious\n")
    rep = cmd_pull(ctx_for(b), prefer_remote=["PLAN.md"], yes=True)
    assert rep.exit_code == 0
    assert (b / "PLAN.md").read_bytes() == b"A\n"
    store = LocalStore(str(b / ".git"))
    entries = store.recovery_entries()
    assert len(entries) == 1 and entries[0]["paths"] == ["PLAN.md"]
    saved = list(Path(entries[0]["directory"]).glob("files/*"))
    assert [p.read_bytes() for p in saved] == [b"B local precious\n"]
    assert git_clean(b)


def test_unsafe_symlink_blocks(pair, ctx_for, tmp_path) -> None:  # type: ignore[no-untyped-def]
    a, b = pair
    outside = tmp_path / "outside.md"
    outside.write_bytes(b"secret")
    (b / "PLAN.md").symlink_to(outside)
    rep = cmd_pull(ctx_for(b))
    assert rep.exit_code == EXIT_USAGE
    assert outside.read_bytes() == b"secret"
    assert not (b / "AGENTS.md").exists()


def test_missing_ignore_rule_on_clone(pair, make_repo, ctx_for) -> None:  # type: ignore[no-untyped-def]
    c = make_repo("c", remote=SSH_REMOTE, exclude=("/AGENTS.md",))
    rep = cmd_pull(ctx_for(c))
    assert rep.exit_code == EXIT_USAGE
    msgs = " ".join(i.message for i in rep.items)
    assert ".git/info/exclude" in msgs
    assert not any((c / n).exists() for n in ("AGENTS.md", "PLAN.md", "TASKS.md"))
    (c / ".git/info/exclude").write_text("/AGENTS.md\n/PLAN.md\n/TASKS.md\n")
    assert cmd_pull(ctx_for(c)).exit_code == 0


def test_formerly_ignored_now_tracked(pair, ctx_for) -> None:  # type: ignore[no-untyped-def]
    a, _ = pair
    git(a, "add", "-f", "PLAN.md")
    (a / "PLAN.md").write_bytes(b"changed\n")
    rep = cmd_push(ctx_for(a))
    assert rep.exit_code == EXIT_USAGE
    assert "tracked by Git" in " ".join(i.message for i in rep.items)


def test_no_unintended_files_transfer(make_repo, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    a = make_repo(
        "a",
        exclude=("/AGENTS.md", ".env", "__pycache__/", "*.bin"),
        files={
            "AGENTS.md": b"a",
            ".env": b"SECRET=1",
            "__pycache__/x.pyc": b"c",
            "w.bin": b"\0" * 100,
        },
    )
    t = server.transport()
    cmd_init(ctx_for(a, transport=t), ["AGENTS.md"])
    cmd_push(ctx_for(a, transport=t))
    cmd_sync(ctx_for(a, transport=t))
    sent = json.dumps(t.calls)
    assert "U0VDUkVU" not in sent and ".env" not in sent and "w.bin" not in sent
    st = Store(server.settings)
    try:
        assert st.conn.execute("SELECT COUNT(*) FROM blobs").fetchone()[0] == 1
    finally:
        st.close()


def test_server_epoch_change_requires_rebaseline(pair, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    a, b = pair
    cmd_pull(ctx_for(b))
    st = Store(server.settings)
    st.conn.execute(
        "UPDATE server_meta SET value='00000000-0000-4000-8000-000000000000' WHERE key='server_epoch'"
    )
    st.close()
    with pytest.raises(RecoveryRequired) as ei:
        cmd_push(ctx_for(b))
    assert ei.value.code == "server_epoch_changed"
    assert any("rebaseline" in w for w in cmd_status(ctx_for(b)).warnings)
    (b / "PLAN.md").write_bytes(b"diverged\n")
    with pytest.raises(UsageError):
        cmd_rebaseline(ctx_for(b), yes=False, confirm=None)
    rep = cmd_rebaseline(ctx_for(b), yes=True, confirm=None)
    assert rep.exit_code == 0
    assert (b / "PLAN.md").read_bytes() == b"diverged\n"
    st2 = states(cmd_status(ctx_for(b)))
    assert st2["AGENTS.md"] == "in_sync" and st2["PLAN.md"] == "conflict"


def test_lost_local_state_is_first_use(pair, ctx_for) -> None:  # type: ignore[no-untyped-def]
    a, _ = pair
    (a / "PLAN.md").write_bytes(b"edited\n")
    LocalStore(str(a / ".git")).state_path.unlink()
    rep = cmd_push(ctx_for(a))
    assert rep.exit_code == EXIT_CONFLICT  # never silently overwrites
    rep = cmd_pull(ctx_for(a))
    assert rep.exit_code == EXIT_CONFLICT
    assert (a / "PLAN.md").read_bytes() == b"edited\n"


def test_offgit_state_invisible_to_git(pair, ctx_for) -> None:  # type: ignore[no-untyped-def]
    a, b = pair
    cmd_pull(ctx_for(b))
    for repo in (a, b):
        assert git_clean(repo)
        assert (repo / ".git" / "offgit" / "state.json").exists()
        mode = os.stat(repo / ".git" / "offgit" / "state.json").st_mode & 0o777
        assert mode == 0o600
