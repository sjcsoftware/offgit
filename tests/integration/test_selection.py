"""``diff --stat``, ``pull PATH...`` and ``pull --select``."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from conftest import Terminal, run_offgit
from offgit.client import (
    Offer,
    cmd_add,
    cmd_diff,
    cmd_diff_stat,
    cmd_init,
    cmd_pull,
    cmd_push,
    cmd_status,
)
from offgit.errors import EXIT_CONFLICT, EXIT_USAGE, UsageError
from offgit.local_state import LocalStore
from offgit.selection import parse_selection

SSH_REMOTE = "git@github.com:reflopai/reflop.git"
FILES = {
    "AGENTS.md": b"agents v1\n",
    "BUGS.md": b"bugs v1\n",
    "PLAN.md": b"plan v1\n",
    "TASKS.md": b"tasks v1\n",
    "docs/a.md": b"a v1\n",
    "docs/deep/b.md": b"b v1\n",
}


def ops(transport) -> list[str]:  # type: ignore[no-untyped-def]
    return [c["operation"] for c in transport.calls]


def states(repo, ctx_for) -> dict[str, str]:  # type: ignore[no-untyped-def]
    return {i.path: i.data["state"] for i in cmd_status(ctx_for(repo)).items}


def bases(repo: Path) -> dict[str, str]:
    state = LocalStore(str(repo / ".git")).load()
    return {p: fb.base_sha256 for p, fb in state.files.items()} if state else {}


@pytest.fixture
def repos(make_repo, ctx_for):  # type: ignore[no-untyped-def]
    """``b`` has: docs/* new, PLAN changed, BUGS in conflict, TASKS local-ahead, AGENTS in sync."""
    a = make_repo("a", files={p: d for p, d in FILES.items() if not p.startswith("docs/")})
    cmd_init(ctx_for(a), sorted(p for p in FILES if not p.startswith("docs/")))
    b = make_repo("b", remote=SSH_REMOTE)
    cmd_pull(ctx_for(b))
    for rel in ("docs/a.md", "docs/deep/b.md"):
        (a / rel).parent.mkdir(parents=True, exist_ok=True)
        (a / rel).write_bytes(FILES[rel])
    cmd_add(ctx_for(a), [], ["docs"])
    (a / "PLAN.md").write_bytes(b"plan v2, longer\n")
    (a / "BUGS.md").write_bytes(b"bugs v2\n")
    cmd_push(ctx_for(a))
    (b / "BUGS.md").write_bytes(b"my own bugs\n")
    (b / "TASKS.md").write_bytes(b"my own tasks\n")
    return a, b


def test_diff_stat(repos, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    _a, b = repos
    store = LocalStore(str(b / ".git"))
    before = sorted((p, p.stat().st_mtime_ns) for p in store.dir.rglob("*"))
    t = server.transport()
    rep = cmd_diff_stat(ctx_for(b, transport=t), [])
    assert ops(t) == ["manifest"]  # no content was requested
    assert sorted((p, p.stat().st_mtime_ns) for p in store.dir.rglob("*")) == before
    doc = rep.to_dict()
    rows = [(f["number"], f["path"], f["state"], f["server_size"], f["local_size"]) for f in doc["files"]]  # fmt: skip
    assert rows == [
        (1, "BUGS.md", "conflict", 8, 12),
        (2, "PLAN.md", "changed", 16, 8),
        (3, "docs/a.md", "new", 5, None),
        (4, "docs/deep/b.md", "new", 5, None),
    ]
    assert doc["totals"] == {
        "pull_count": 3, "pull_bytes": 26, "conflict_count": 1, "conflict_bytes": 8,
    }  # fmt: skip
    assert [c["path"] for c in doc["local_ahead"]] == ["TASKS.md"] and doc["unsafe"] == []
    assert rep.summary == "3 to pull, 26 B · 1 conflict · 1 local ahead"
    assert [f["path"] for f in cmd_diff_stat(ctx_for(b), ["docs/"]).to_dict()["files"]] == [
        "docs/a.md",
        "docs/deep/b.md",
    ]
    with pytest.raises(UsageError):
        cmd_diff_stat(ctx_for(b), ["nope.md"])


def test_plain_diff_is_unchanged(repos, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    _a, b = repos
    t = server.transport()
    rep = cmd_diff(ctx_for(b, transport=t), ["PLAN.md"])
    assert ops(t) == ["manifest", "fetch"]
    assert rep.text is not None
    assert rep.text.splitlines()[2:] == ["@@ -1 +1 @@", "-plan v2, longer", "+plan v1"]
    assert not (b / ".git/offgit/staging").exists() or not any(
        (b / ".git/offgit/staging").iterdir()
    )


def test_partial_pull_leaves_the_rest_alone(repos, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    _a, b = repos
    states_before, bases_before = states(b, ctx_for), bases(b)
    assert cmd_pull(ctx_for(b)).exit_code == EXIT_CONFLICT  # plain pull: any conflict blocks
    t = server.transport()
    rep = cmd_pull(ctx_for(b, transport=t), paths=["docs/a.md", "PLAN.md"])
    assert rep.exit_code == 0 and rep.data["downloaded"] == ["PLAN.md", "docs/a.md"]
    got = [x for c in t.calls if c["operation"] == "blob_get" for x in c["blobs"]]
    assert len(got) == 2
    assert rep.data["left_out"] == ["BUGS.md", "docs/deep/b.md"]
    assert rep.data["fully_synchronized"] is False
    assert "2 left out" in (rep.summary or "") and rep.summary_style == "warn"
    after = states(b, ctx_for)
    assert after == {**states_before, "PLAN.md": "in_sync", "docs/a.md": "in_sync"}
    changed = {p for p, sha in bases(b).items() if bases_before.get(p) != sha}
    assert changed == {"PLAN.md", "docs/a.md"}
    assert (b / "BUGS.md").read_bytes() == b"my own bugs\n"
    assert not (b / "docs/deep").exists()


def test_selection_rules(repos, ctx_for, tmp_path) -> None:  # type: ignore[no-untyped-def]
    _a, b = repos
    # a conflict inside the selection blocks all of it
    rep = cmd_pull(ctx_for(b), paths=["*.md"])
    assert rep.exit_code == EXIT_CONFLICT and (b / "PLAN.md").read_bytes() == b"plan v1\n"
    # so does an unsafe file, but only inside the selection
    (b / "docs").mkdir()
    (b / "docs" / "a.md").symlink_to(tmp_path / "elsewhere")
    assert cmd_pull(ctx_for(b), paths=["docs"]).exit_code == EXIT_USAGE
    assert cmd_pull(ctx_for(b), paths=["docs/deep/"]).exit_code == 0
    # already in sync is not an error, matching nothing is
    assert cmd_pull(ctx_for(b), paths=["AGENTS.md"]).data["downloaded"] == []
    with pytest.raises(UsageError) as ei:
        cmd_pull(ctx_for(b), paths=["PLAN.md", "nope/*"])
    assert ei.value.code == "no_match" and (b / "PLAN.md").read_bytes() == b"plan v1\n"
    # --prefer-remote must be part of the selection
    with pytest.raises(UsageError) as ei:
        cmd_pull(ctx_for(b), paths=["PLAN.md"], prefer_remote=["BUGS.md"], yes=True)
    assert ei.value.code == "not_selected"
    rep = cmd_pull(ctx_for(b), paths=["PLAN.md", "BUGS.md"], prefer_remote=["BUGS.md"], yes=True)
    assert rep.exit_code == 0 and (b / "BUGS.md").read_bytes() == b"bugs v2\n"


def test_dry_run_with_a_selection(repos, ctx_for) -> None:  # type: ignore[no-untyped-def]
    _a, b = repos
    before = LocalStore(str(b / ".git")).state_path.read_bytes()
    for kw in ({"paths": ["docs/"]}, {"choose": lambda offer: {"docs/a.md", "docs/deep/b.md"}}):
        rep = cmd_pull(ctx_for(b), dry_run=True, **kw)
        assert rep.data["planned_downloads"] == ["docs/a.md", "docs/deep/b.md"]
        assert rep.data["downloaded"] == [] and not (b / "docs").exists()
    assert LocalStore(str(b / ".git")).state_path.read_bytes() == before


def test_first_pull_of_one_file(make_repo, ctx_for) -> None:  # type: ignore[no-untyped-def]
    a = make_repo("a", files=FILES)
    cmd_init(ctx_for(a), sorted(FILES))
    b = make_repo("b", files={"PLAN.md": b"different\n"})
    rep = cmd_pull(ctx_for(b), paths=["docs/"])
    assert rep.exit_code == 0 and set(bases(b)) == {"docs/a.md", "docs/deep/b.md"}
    assert states(b, ctx_for)["PLAN.md"] == "conflict"
    rep = cmd_pull(ctx_for(b), paths=["."], prefer_remote=["PLAN.md"], yes=True)
    assert rep.data["left_out"] == [] and rep.data["fully_synchronized"] is True


# ---------------------------------------------------------------------------
# --select


def test_select_uses_the_same_list_and_no_lock(repos, ctx_for) -> None:  # type: ignore[no-untyped-def]
    _a, b = repos
    seen: list[Offer] = []

    def choose(offer: Offer) -> set[str]:
        seen.append(offer)
        with LocalStore(str(b / ".git")).lock():  # would fail if pull held it
            pass
        assert offer.problem({"BUGS.md", "PLAN.md"}) and not offer.problem({"PLAN.md"})
        return parse_selection("2,docs/deep", offer.listing)

    rep = cmd_pull(ctx_for(b), choose=choose)
    stat = [c["path"] for c in cmd_diff_stat(ctx_for(b), []).to_dict()["files"]]
    assert rep.data["downloaded"] == ["PLAN.md", "docs/deep/b.md"]
    assert [c.path for c in seen[0].listing.changes if c.path not in rep.data["downloaded"]] == stat
    assert rep.data["left_out"] == ["BUGS.md", "docs/a.md"]


def test_cancel_changes_nothing(repos, ctx_for) -> None:  # type: ignore[no-untyped-def]
    _a, b = repos
    before = states(b, ctx_for)
    with pytest.raises(UsageError) as ei:
        cmd_pull(ctx_for(b), choose=lambda offer: None)
    assert ei.value.code == "aborted" and states(b, ctx_for) == before


def test_select_and_paths_exclude_each_other(repos, ctx_for) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(UsageError):
        cmd_pull(ctx_for(repos[1]), choose=lambda offer: set(), paths=["PLAN.md"])


def test_server_change_while_choosing(repos, ctx_for) -> None:  # type: ignore[no-untyped-def]
    a, b = repos
    offers: list[Offer] = []

    def choose(offer: Offer) -> set[str]:
        offers.append(offer)
        if len(offers) == 1:  # an unselected file changes: no need to ask again
            (a / "AGENTS.md").write_bytes(b"agents v2\n")
        elif len(offers) == 2:  # the selected one changes: ask again
            (a / "PLAN.md").write_bytes(b"plan v3\n")
        cmd_push(ctx_for(a))
        return {"docs/a.md"} if len(offers) == 1 else {"PLAN.md"}

    assert cmd_pull(ctx_for(b), choose=choose).data["downloaded"] == ["docs/a.md"]
    assert len(offers) == 1
    rep = cmd_pull(ctx_for(b), choose=choose)
    assert len(offers) == 3 and offers[1].notice is None
    assert "PLAN.md" in (offers[2].notice or "")
    assert rep.data["downloaded"] == ["PLAN.md"] and (b / "PLAN.md").read_bytes() == b"plan v3\n"


def test_local_edit_while_choosing(repos, ctx_for) -> None:  # type: ignore[no-untyped-def]
    _a, b = repos
    notices: list[str | None] = []

    def choose(offer: Offer) -> set[str] | None:
        notices.append(offer.notice)
        if len(notices) == 1:
            (b / "PLAN.md").write_bytes(b"typed meanwhile\n")
            return {"PLAN.md"}
        assert offer.problem({"PLAN.md"})  # now a conflict
        return None

    with pytest.raises(UsageError):
        cmd_pull(ctx_for(b), choose=choose)
    assert len(notices) == 2 and (b / "PLAN.md").read_bytes() == b"typed meanwhile\n"


@pytest.mark.parametrize("interactive", [True, False])
def test_server_change_between_plan_and_download(repos, ctx_for, server, interactive) -> None:  # type: ignore[no-untyped-def]
    a, b = repos
    fired = []

    def push_first(req) -> None:  # type: ignore[no-untyped-def]
        if req["operation"] == "fetch" and not fired:
            fired.append(1)
            (a / "PLAN.md").write_bytes(b"plan v3\n")
            (a / "docs/new.md").write_bytes(b"new\n")
            cmd_add(ctx_for(a), ["docs/new.md"])
            cmd_push(ctx_for(a))

    asked: list[Offer] = []

    def choose(offer: Offer) -> set[str]:
        asked.append(offer)
        return {"PLAN.md", "docs/a.md"}

    kw = {"choose": choose} if interactive else {"paths": ["PLAN.md", "docs/"]}
    rep = cmd_pull(ctx_for(b, transport=server.transport(before_send=push_first)), **kw)
    assert (b / "PLAN.md").read_bytes() == b"plan v3\n"
    assert any("re-planning" in w for w in rep.warnings)
    if interactive:  # PLAN.md is not what was shown, so it was shown again
        assert len(asked) == 2 and "PLAN.md" in (asked[1].notice or "")
        assert not (b / "docs/new.md").exists()
    else:  # the paths were resolved again
        assert (b / "docs/new.md").exists()


def test_nothing_to_select(make_repo, ctx_for) -> None:  # type: ignore[no-untyped-def]
    a = make_repo("a", files={"PLAN.md": b"x"})
    cmd_init(ctx_for(a), ["PLAN.md"])
    rep = cmd_pull(ctx_for(a), choose=lambda offer: pytest.fail("asked about nothing"))
    assert "Nothing to pull" in (rep.summary or "") and rep.data["fully_synchronized"]


# ---------------------------------------------------------------------------
# CLI


@pytest.fixture
def cli_repos(repos, fake_ssh):  # type: ignore[no-untyped-def]
    return repos


def test_stat_cli(cli_repos) -> None:  # type: ignore[no-untyped-def]
    _a, b = cli_repos
    proc = run_offgit(b, "diff", "--stat")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines()[2:] == [
        "  #  STATE     SIZE      PATH",
        "  1  conflict  8 B       BUGS.md  (local 12 B)",
        "  2  changed   16 B      PLAN.md  (local 8 B)",
        "  3  new       5 B       docs/a.md",
        "  4  new       5 B       docs/deep/b.md",
        "",
        "Not to pull:",
        "  local ahead   13 B      TASKS.md",
        "",
        "! 3 to pull, 26 B · 1 conflict · 1 local ahead",
    ]
    doc = json.loads(run_offgit(b, "diff", "--stat", "docs", "--json").stdout)
    assert [f["path"] for f in doc["files"]] == ["docs/a.md", "docs/deep/b.md"]
    assert doc["totals"]["pull_bytes"] == 10


def test_pull_paths_cli_and_refusals(cli_repos) -> None:  # type: ignore[no-untyped-def]
    _a, b = cli_repos
    proc = run_offgit(b, "pull", "--select")
    assert proc.returncode == 2 and "pull PATH" in proc.stderr
    proc = run_offgit(b, "pull", "--select", "--json")
    assert proc.returncode == 2
    assert json.loads(proc.stdout)["error"]["code"] == "not_interactive"
    assert run_offgit(b, "pull", "--select", "docs").returncode == 2
    proc = run_offgit(b, "pull", "nope")
    assert proc.returncode == 2 and "No registered file matches: nope" in proc.stderr
    proc = run_offgit(b, "pull", "docs/**/b.md", "--json")
    doc = json.loads(proc.stdout)
    assert proc.returncode == 0 and doc["downloaded"] == ["docs/deep/b.md"]
    assert doc["fully_synchronized"] is False and "PLAN.md" in doc["left_out"]


def test_select_dialogue(cli_repos) -> None:  # type: ignore[no-untyped-def]
    _a, b = cli_repos
    term = Terminal(b, "pull", "--select")
    term.expect("Enter cancels")
    term.expect("Pull: ")
    assert "conflict  8 B       BUGS.md" in term.text
    for bad, why in (("9\n", "not in the list"), ("zzz\n", "matches nothing"), ("all\n", "In conflict: BUGS.md")):  # fmt: skip
        term.send(bad)
        term.expect(why)
        term.expect("Pull: ")
    term.send("2, docs/\n")
    term.expect("Pull 3 files, 26 B? [y/N]")
    term.send("y\n")
    term.expect("Pulled 3 files")
    assert term.close() == 0
    assert (b / "docs/deep/b.md").exists() and (b / "BUGS.md").read_bytes() == b"my own bugs\n"


@pytest.mark.parametrize(("keys", "code"), [("\n", 2), ("3\nn\n", 2), ("\x03", 130), ("\x04", 130)])
def test_leaving_the_dialogue(cli_repos, keys, code) -> None:  # type: ignore[no-untyped-def]
    _a, b = cli_repos
    term = Terminal(b, "pull", "--select")
    term.expect("Pull: ")
    for line in keys.splitlines(keepends=True):
        term.send(line)
        if line == "3\n":
            term.expect("[y/N]")
    term.expect("✗")
    assert "Unexpected" not in term.text
    assert term.close() == code and not (b / "docs").exists()


def test_long_lists_end_with_a_directory_overview(make_repo, ctx_for, fake_ssh) -> None:  # type: ignore[no-untyped-def]
    files = {f"docs/run{i % 3}/f{i:02}.txt": b"x" * 100 for i in range(30)}
    a = make_repo("a", files=files)
    cmd_init(ctx_for(a), sorted(files))
    b = make_repo("b", remote=SSH_REMOTE)
    term = Terminal(b, "pull", "--select")
    term.expect("Pull: ")
    assert re.search(r"Directories:\s+30 files\s+3\.0 kB\s+docs/\s+10 files\s+1\.0 kB\s+docs/run0/", term.text)  # fmt: skip
    term.send("docs/run1/\n")
    term.expect("Pull 10 files, 1.0 kB?")
    term.send("y\n")
    term.expect("20 left out")
    assert term.close() == 0
