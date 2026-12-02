"""Thin, read-only wrapper around the ``git`` executable.

offgit never edits Git configuration, ignore files, the index or history, and
never contacts a remote.  Paths are passed with ``GIT_LITERAL_PATHSPECS=1`` so
pathspec magic and globbing never apply.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass

from offgit.errors import ConfigError, RepoError

GIT_TIMEOUT = 30
MAX_GIT_OUTPUT = 8 * 1024 * 1024


def _git_env(literal: bool = True) -> dict[str, str]:
    env = dict(os.environ)
    if literal:
        env["GIT_LITERAL_PATHSPECS"] = "1"
    else:
        env.pop("GIT_LITERAL_PATHSPECS", None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX"):
        env.pop(var, None)
    return env


def git_executable() -> str:
    exe = shutil.which("git")
    if not exe:
        raise ConfigError("git executable not found on PATH", code="git_missing")
    return exe


def run_git(
    args: list[str],
    cwd: str,
    *,
    input_bytes: bytes | None = None,
    check: bool = True,
    literal: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    try:
        proc = subprocess.run(
            [git_executable(), "-c", "core.quotepath=off", *args],
            cwd=cwd,
            input=input_bytes,
            stdin=None if input_bytes is not None else subprocess.DEVNULL,
            capture_output=True,
            env=_git_env(literal),
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RepoError(f"git {args[0]} timed out", code="git_timeout") from exc
    if len(proc.stdout) > MAX_GIT_OUTPUT:
        raise RepoError(f"git {args[0]} produced too much output", code="git_output")
    if check and proc.returncode != 0:
        msg = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise RepoError(
            f"git {args[0]} failed: {msg[-1] if msg else 'exit ' + str(proc.returncode)}",
            code="git_failed",
        )
    return proc


@dataclass(frozen=True)
class Worktree:
    root: str  # resolved top-level directory
    git_dir: str  # absolute per-worktree git dir


def find_worktree(cwd: str | None = None) -> Worktree:
    """Return the worktree whose top-level directory is exactly ``cwd``.

    Never walks up silently: launching from a subdirectory is an error.
    """
    cwd = cwd or os.getcwd()
    probe = run_git(
        ["rev-parse", "--is-bare-repository", "--is-inside-work-tree"], cwd, check=False
    )
    if probe.returncode != 0:
        raise RepoError(
            "Not inside a Git working tree",
            code="not_a_git_repository",
            hint="Run offgit from the top-level directory of a Git clone",
        )
    lines = probe.stdout.decode().split()
    if lines and lines[0] == "true":
        raise RepoError("offgit does not operate on bare repositories", code="bare_repository")
    if len(lines) < 2 or lines[1] != "true":
        raise RepoError(
            "Not inside a Git working tree",
            code="not_a_git_repository",
            hint="Run offgit from the top-level directory of a Git clone",
        )
    out = run_git(["rev-parse", "--show-toplevel", "--absolute-git-dir"], cwd).stdout
    parts = out.decode("utf-8", "surrogateescape").splitlines()
    if len(parts) != 2:
        raise RepoError("Unexpected output from git rev-parse", code="git_output")
    toplevel, git_dir = parts
    real_cwd = os.path.realpath(cwd)
    real_top = os.path.realpath(toplevel)
    if real_cwd != real_top:
        raise RepoError(
            "offgit must be run from the top-level directory of the Git working tree",
            code="not_repository_root",
            hint=f"cd {real_top}",
            details={"root": real_top},
        )
    return Worktree(root=real_top, git_dir=os.path.realpath(git_dir))


def list_remotes(root: str) -> list[str]:
    out = run_git(["remote"], root).stdout.decode("utf-8", "replace")
    return [r for r in out.splitlines() if r]


def remote_url(root: str, name: str) -> str:
    """Return the fetch URL of remote ``name`` (``git remote get-url``; no network)."""
    if not name or name.startswith("-") or "\n" in name:
        raise ConfigError(f"Invalid remote name {name!r}")
    proc = run_git(["remote", "get-url", "--", name], root, check=False)
    if proc.returncode != 0:
        remotes = list_remotes(root)
        hint = (
            f"Available remotes: {', '.join(remotes)}. Select one with --remote NAME"
            if remotes
            else "Add a Git remote (e.g. git remote add origin <url>) first"
        )
        raise RepoError(f"Git remote {name!r} is not configured", code="remote_missing", hint=hint)
    url = proc.stdout.decode("utf-8", "replace").strip()
    if not url or "\n" in url:
        raise RepoError(f"Git remote {name!r} has no single URL", code="remote_missing")
    return url


def _nul_list(data: bytes) -> list[str]:
    return [p.decode("utf-8", "surrogateescape") for p in data.split(b"\0") if p]


def ignored_paths(root: str, paths: Iterable[str]) -> set[str]:
    """Subset of ``paths`` that Git considers ignored (all ignore sources, via git itself).

    ``check-ignore`` does not support ``GIT_LITERAL_PATHSPECS``; it matches each
    pathname literally (no globbing) but would interpret a leading ``:(magic)``.
    Prefixing ``./`` to a path starting with ``:`` disables magic; git echoes
    the input form back.  (Always prefixing would break literal ``*`` names.)
    """
    plist = list(paths)
    if not plist:
        return set()
    payload = b"".join(
        (b"./" if p.startswith(":") else b"") + p.encode("utf-8") + b"\0" for p in plist
    )
    proc = run_git(
        ["check-ignore", "-z", "--stdin"], root, input_bytes=payload, check=False, literal=False
    )
    if proc.returncode not in (0, 1):
        msg = proc.stderr.decode("utf-8", "replace").strip()
        raise RepoError(f"git check-ignore failed: {msg}", code="git_failed")
    out = {p[2:] if p.startswith("./:") else p for p in _nul_list(proc.stdout)}
    return out & set(plist)


def tracked_paths(root: str, paths: Iterable[str]) -> set[str]:
    """Subset of ``paths`` that are tracked in the index (literal pathspecs)."""
    plist = list(paths)
    if not plist:
        return set()
    out = run_git(["ls-files", "-z", "--cached", "--", *plist], root).stdout
    return set(_nul_list(out)) & set(plist)


def ignored_untracked_under(root: str, directory: str) -> list[str]:
    """Untracked files under ``directory`` that Git ignores (all ignore sources).

    ``directory`` is relative to ``root``; ``""`` means the whole worktree.  Nested
    repositories appear as entries ending in ``/``; callers decide what to do with them.
    """
    args = ["ls-files", "-z", "--others", "--ignored", "--exclude-standard"]
    if directory:
        args += ["--", directory]
    return sorted(_nul_list(run_git(args, root).stdout))


def ignore_hint(path: str) -> str:
    return (
        f"Add an exact ignore rule, e.g. append '/{path}' to .git/info/exclude (private) "
        f"or .gitignore (shared), then retry. offgit never edits ignore files."
    )
