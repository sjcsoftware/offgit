import os
import stat
from pathlib import Path

import pytest

from offgit.errors import LocalChangedError, PathError, UnsafeLocalFile
from offgit.hashing import sha256_hex
from offgit.paths import Root, check_collisions, normalize_user_path, validate_rel_path


@pytest.mark.parametrize(
    "path",
    ["AGENTS.md", "docs/arch notes.md", "日本語/メモ.md", "a/b/c/d.txt", ".env.example", "x..y"],
)
def test_valid_paths(path: str) -> None:
    assert validate_rel_path(path) == path


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/etc/passwd",
        "../x",
        "a/../b",
        "./a",
        "a/./b",
        "a//b",
        "a/",
        "a\\b",
        ".git/config",
        "sub/.GIT/x",
        ".Git",
        "a\x00b",
        "a\nb",
        "é.md",  # NFD
        ".a.md.offgit-tmp-0011",
        "*.md",
        "a?.md",
        "[x].md",
    ],
)
def test_invalid_paths(path: str) -> None:
    with pytest.raises(PathError):
        validate_rel_path(path)


def test_normalize_user_path_strips_dot_slash() -> None:
    assert normalize_user_path("./PLAN.md") == "PLAN.md"


def test_collisions() -> None:
    check_collisions(["A.md", "B.md", "docs/a.md"])
    with pytest.raises(PathError):
        check_collisions(["Plan.md", "PLAN.md"])
    with pytest.raises(PathError):
        check_collisions(["docs", "docs/a.md"])
    with pytest.raises(PathError):
        check_collisions(["Docs", "docs/a.md"])
    with pytest.raises(PathError):
        check_collisions(["a.md", "a.md"])


def test_inspect_and_symlinks(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "f.md").write_bytes(b"x")
    (tmp_path / "link").symlink_to(tmp_path / "real")
    (tmp_path / "f.md").symlink_to(tmp_path / "real" / "f.md")
    with Root(str(tmp_path)) as root:
        assert root.inspect("real/f.md", max_bytes=10).sha256 == sha256_hex(b"x")
        assert not root.inspect("nope.md", max_bytes=10).exists
        assert not root.inspect("nodir/x.md", max_bytes=10).exists
        with pytest.raises(UnsafeLocalFile):
            root.inspect("link/f.md", max_bytes=10)
        with pytest.raises(UnsafeLocalFile):
            root.inspect("f.md", max_bytes=10)
        with pytest.raises(UnsafeLocalFile):
            root.atomic_write("link/new.md", b"y", expected_sha256=None, max_bytes=10)
        with pytest.raises(UnsafeLocalFile):
            root.atomic_write("f.md", b"y", expected_sha256=sha256_hex(b"x"), max_bytes=10)
    assert (tmp_path / "real" / "f.md").read_bytes() == b"x"
    assert not (tmp_path / "real" / "new.md").exists()


def test_special_files_and_dirs(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "fifo")
    (tmp_path / "dir.md").mkdir()
    with Root(str(tmp_path)) as root:
        with pytest.raises(UnsafeLocalFile):
            root.inspect("fifo", max_bytes=10)
        with pytest.raises(UnsafeLocalFile):
            root.inspect("dir.md", max_bytes=10)


def test_size_limit(tmp_path: Path) -> None:
    (tmp_path / "big").write_bytes(b"x" * 11)
    with Root(str(tmp_path)) as root, pytest.raises(UnsafeLocalFile) as ei:
        root.inspect("big", max_bytes=10)
    assert ei.value.code == "file_too_large"


def test_nested_repo_boundary(tmp_path: Path) -> None:
    (tmp_path / "sub" / ".git").mkdir(parents=True)
    (tmp_path / "sub" / "x.md").write_text("x")
    with Root(str(tmp_path)) as root, pytest.raises(UnsafeLocalFile) as ei:
        root.inspect("sub/x.md", max_bytes=10)
    assert ei.value.code == "nested_repository"


def test_atomic_write_new_and_replace(tmp_path: Path) -> None:
    with Root(str(tmp_path)) as root:
        root.atomic_write("deep/dir/new.md", b"\r\nbin\x00", expected_sha256=None, max_bytes=100)
        p = tmp_path / "deep/dir/new.md"
        assert p.read_bytes() == b"\r\nbin\x00"
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
        os.chmod(p, 0o4755)  # setuid must be stripped, ordinary bits kept
        root.atomic_write(
            "deep/dir/new.md", b"2", expected_sha256=sha256_hex(b"\r\nbin\x00"), max_bytes=100
        )
        assert p.read_bytes() == b"2"
        assert stat.S_IMODE(p.stat().st_mode) == 0o755
        with pytest.raises(LocalChangedError):
            root.atomic_write(
                "deep/dir/new.md", b"3", expected_sha256=sha256_hex(b"other"), max_bytes=100
            )
        with pytest.raises(LocalChangedError):
            root.atomic_write("deep/dir/new.md", b"3", expected_sha256=None, max_bytes=100)
    assert p.read_bytes() == b"2"
    leftovers = [n for n in os.listdir(tmp_path / "deep/dir") if "offgit-tmp" in n]
    assert leftovers == []


def test_atomic_write_breaks_hardlink_without_touching_other_link(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_bytes(b"old")
    os.link(tmp_path / "a.md", tmp_path / "other")
    with Root(str(tmp_path)) as root:
        root.atomic_write("a.md", b"new", expected_sha256=sha256_hex(b"old"), max_bytes=10)
    assert (tmp_path / "a.md").read_bytes() == b"new"
    assert (tmp_path / "other").read_bytes() == b"old"
