from pathlib import Path

import pytest

from conftest import client_config, git
from offgit import gitrepo
from offgit.client import cmd_init, open_context
from offgit.errors import OffgitError, RepoError


def test_root_ok_and_subdir_rejected(make_repo, server) -> None:  # type: ignore[no-untyped-def]
    repo = make_repo("r")
    (repo / "sub").mkdir()
    wt = gitrepo.find_worktree(str(repo))
    assert wt.root == str(repo.resolve())
    with pytest.raises(RepoError) as ei:
        gitrepo.find_worktree(str(repo / "sub"))
    assert ei.value.code == "not_repository_root"
    assert "cd " in (ei.value.hint or "")


def test_symlinked_root_alias_allowed(make_repo, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    repo = make_repo("r")
    alias = tmp_path / "alias"
    alias.symlink_to(repo)
    assert gitrepo.find_worktree(str(alias)).root == str(repo.resolve())


def test_not_a_repo(tmp_path: Path) -> None:
    with pytest.raises(RepoError) as ei:
        gitrepo.find_worktree(str(tmp_path))
    assert ei.value.code == "not_a_git_repository"


def test_bare_repo_rejected(tmp_path: Path) -> None:
    bare = tmp_path / "b.git"
    git(tmp_path, "init", "-q", "--bare", str(bare))
    with pytest.raises(RepoError) as ei:
        gitrepo.find_worktree(str(bare))
    assert ei.value.code == "bare_repository"


def test_linked_worktree_has_own_git_dir(make_repo, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    repo = make_repo("r")
    wt2 = tmp_path / "wt2"
    git(repo, "worktree", "add", "-q", str(wt2))
    a = gitrepo.find_worktree(str(repo))
    b = gitrepo.find_worktree(str(wt2))
    assert a.git_dir != b.git_dir
    assert b.git_dir.startswith(a.git_dir)  # .git/worktrees/wt2


def test_missing_origin_and_remote_selection(make_repo, server) -> None:  # type: ignore[no-untyped-def]
    repo = make_repo("r", remote=None)
    git(repo, "remote", "add", "upstream", "git@github.com:a/b.git")
    with pytest.raises(RepoError) as ei:
        open_context(client_config(), cwd=str(repo), transport=server.transport())
    assert ei.value.code == "remote_missing"
    assert "upstream" in (ei.value.hint or "")
    ctx = open_context(
        client_config(), cwd=str(repo), remote="upstream", transport=server.transport()
    )
    assert ctx.identity.canonical == "github.com/a/b"


def test_changed_remote_fails(make_repo, server, ctx_for) -> None:  # type: ignore[no-untyped-def]
    repo = make_repo("r", files={"AGENTS.md": b"a"})
    cmd_init(ctx_for(repo), ["AGENTS.md"])
    git(repo, "remote", "set-url", "origin", "git@github.com:someone-else/reflop.git")
    with pytest.raises(OffgitError) as ei:
        ctx_for(repo)
    assert ei.value.code == "remote_changed"


def test_ignore_checks_use_git(make_repo) -> None:  # type: ignore[no-untyped-def]
    repo = make_repo("r", exclude=("*.md", "!README.md", "/notes/"))
    (repo / "x.md").write_text("x")
    (repo / ".gitignore").write_text("/global-ignored.txt\n")
    ignored = gitrepo.ignored_paths(
        str(repo), ["x.md", "README.md", "notes/a.txt", "global-ignored.txt", "other.txt"]
    )
    assert ignored == {"x.md", "notes/a.txt", "global-ignored.txt"}
    assert gitrepo.tracked_paths(str(repo), ["README.md", "x.md"]) == {"README.md"}


def test_literal_pathspecs(make_repo) -> None:  # type: ignore[no-untyped-def]
    repo = make_repo("r", exclude=("/*.md",))
    (repo / "a.md").write_text("x")
    # ls-files uses literal pathspecs: '*.md' does not match README.md
    assert gitrepo.tracked_paths(str(repo), ["*.md"]) == set()
    assert gitrepo.tracked_paths(str(repo), [":(glob)*.md"]) == set()
    (repo / ":(glob)b.md").write_text("x")
    assert gitrepo.ignored_paths(str(repo), [":(glob)b.md", "a.md", "zz.txt"]) == {
        ":(glob)b.md",
        "a.md",
    }


def test_submodule_boundary(make_repo, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    inner = make_repo("inner", remote="https://github.com/a/inner.git")
    outer = make_repo("outer", exclude=("/sub/NOTES.md", "/NOTES.md"))
    git(outer, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(inner), "sub")
    (outer / "sub" / "NOTES.md").write_text("x")
    # from the outer project, a path inside the submodule crosses a repository boundary
    from offgit.errors import UnsafeLocalFile
    from offgit.paths import Root

    with Root(str(outer)) as root, pytest.raises(UnsafeLocalFile) as ei:
        root.inspect("sub/NOTES.md", max_bytes=100)
    assert ei.value.code == "nested_repository"
    # invoked at its own root, the submodule is its own project
    sub = gitrepo.find_worktree(str(outer / "sub"))
    assert sub.root == str((outer / "sub").resolve())
    assert gitrepo.remote_url(sub.root, "origin").endswith("inner")
