"""Registry path validation and race-resistant local file operations.

All local reads/writes go through a directory file descriptor opened on the
project root and walk each component with ``O_NOFOLLOW | O_DIRECTORY`` so a
symlink planted in an ancestor (or at the target) is refused instead of
followed.  Writes use a temp file in the destination directory, ``fsync``,
``os.replace`` relative to the parent dirfd, then ``fsync`` of the directory.

Residual risk (documented in docs/security.md): a malicious local process
running as the same user can still race between our final re-hash and the
rename; offgit narrows that window but cannot close it without a filesystem
transaction.
"""

from __future__ import annotations

import contextlib
import errno
import os
import secrets
import stat
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from offgit.errors import LocalChangedError, PathError, UnsafeLocalFile
from offgit.hashing import sha256_hex

MAX_PATH_BYTES = 1024
MAX_COMPONENT_BYTES = 255
TEMP_MARKER = ".offgit-tmp-"

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


def validate_rel_path(path: str) -> str:
    """Validate a registry path. Returns it unchanged or raises PathError."""
    if not isinstance(path, str) or path == "":
        raise PathError("Path is empty")
    if len(path.encode("utf-8", "surrogatepass")) > MAX_PATH_BYTES:
        raise PathError(f"Path is too long: {path!r}")
    try:
        path.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise PathError(f"Path is not valid UTF-8: {path!r}") from exc
    for ch in path:
        if ord(ch) < 0x20 or ord(ch) == 0x7F or 0x80 <= ord(ch) <= 0x9F:
            raise PathError(f"Path contains control characters: {path!r}")
    if "\\" in path:
        raise PathError(f"Path contains a backslash: {path!r}", hint="Use '/' separators")
    if any(ch in path for ch in "*?[]"):
        raise PathError(
            f"Path contains glob metacharacters (* ? [ ]): {path!r}",
            hint="offgit registers exact paths only; Git's ignore checks treat these characters "
            "inconsistently, so they are not supported",
        )
    if path.startswith("/"):
        raise PathError(f"Absolute paths are not allowed: {path!r}")
    if path.endswith("/"):
        raise PathError(f"Path must name a file, not end with '/': {path!r}")
    if unicodedata.normalize("NFC", path) != path:
        raise PathError(
            f"Path is not Unicode NFC-normalized: {path!r}",
            hint="Rename the file to its NFC form (macOS may store NFD names); see docs/security.md",
        )
    for comp in path.split("/"):
        if comp == "":
            raise PathError(f"Path has an empty component: {path!r}")
        if comp in (".", ".."):
            raise PathError(f"Path has a '.' or '..' component: {path!r}")
        if comp.casefold() == ".git":
            raise PathError(f"Paths inside .git are not allowed: {path!r}")
        if len(comp.encode("utf-8")) > MAX_COMPONENT_BYTES:
            raise PathError(f"Path component is too long: {path!r}")
        if TEMP_MARKER in comp:
            raise PathError(f"Path uses offgit's reserved temp-file marker: {path!r}")
    return path


def normalize_user_path(arg: str) -> str:
    """Turn a CLI argument into a registry path (only strips a leading './')."""
    p = arg
    while p.startswith("./"):
        p = p[2:]
    return validate_rel_path(p)


def collision_key(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


def check_collisions(paths: Iterable[str]) -> None:
    """Reject case/NFC-fold collisions and file-vs-directory prefix collisions."""
    seen: dict[str, str] = {}
    keys: list[tuple[str, str]] = []
    for p in paths:
        k = collision_key(p)
        if k in seen and seen[k] != p:
            raise PathError(f"Paths collide on case-insensitive filesystems: {seen[k]!r} and {p!r}")
        if k in seen:
            raise PathError(f"Path listed twice: {p!r}")
        seen[k] = p
        keys.append((k, p))
    folded = {k for k, _ in keys}
    for k, p in keys:
        parts = k.split("/")
        for i in range(1, len(parts)):
            prefix = "/".join(parts[:i])
            if prefix in folded:
                raise PathError(f"Path {p!r} would be inside registered file {prefix!r}")


# ---------------------------------------------------------------------------
# dirfd based operations


@dataclass(frozen=True)
class LocalFile:
    """Result of inspecting one registered path on disk."""

    path: str
    exists: bool
    data: bytes | None = None
    sha256: str | None = None
    mode: int | None = None
    nlink: int = 1

    @property
    def size(self) -> int | None:
        return None if self.data is None else len(self.data)


class Root:
    """An open handle on the project root directory."""

    def __init__(self, root: str) -> None:
        self.path = root
        try:
            self.fd = os.open(root, os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC)
        except OSError as exc:
            raise PathError(f"Cannot open project root {root!r}: {exc.strerror}") from exc

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def __enter__(self) -> Root:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- directory walking -------------------------------------------------

    @contextlib.contextmanager
    def parent_dir(self, rel: str, *, create: bool = False) -> Iterator[int]:
        """Yield an fd for the parent directory of ``rel`` (never following symlinks)."""
        validate_rel_path(rel)
        comps = rel.split("/")[:-1]
        fds: list[int] = []
        cur = self.fd
        try:
            for comp in comps:
                try:
                    st = os.stat(comp, dir_fd=cur, follow_symlinks=False)
                except FileNotFoundError:
                    if not create:
                        raise
                    os.mkdir(comp, 0o777, dir_fd=cur)  # umask applies
                    st = os.stat(comp, dir_fd=cur, follow_symlinks=False)
                if stat.S_ISLNK(st.st_mode):
                    raise UnsafeLocalFile(f"{rel}: ancestor {comp!r} is a symlink", code="symlink")
                if not stat.S_ISDIR(st.st_mode):
                    raise UnsafeLocalFile(
                        f"{rel}: ancestor {comp!r} is not a directory", code="not_a_directory"
                    )
                try:
                    nfd = os.open(
                        comp, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC, dir_fd=cur
                    )
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise UnsafeLocalFile(
                            f"{rel}: ancestor {comp!r} changed or is a symlink", code="symlink"
                        ) from exc
                    raise
                fds.append(nfd)
                nst = os.fstat(nfd)
                if (nst.st_dev, nst.st_ino) != (st.st_dev, st.st_ino):
                    raise UnsafeLocalFile(f"{rel}: ancestor {comp!r} was replaced", code="race")
                cur = nfd
                if _exists(".git", cur):
                    raise UnsafeLocalFile(
                        f"{rel}: crosses a nested Git repository boundary at {comp!r}",
                        code="nested_repository",
                    )
            yield cur
        finally:
            for fd in reversed(fds):
                os.close(fd)

    # -- reading -----------------------------------------------------------

    def inspect(self, rel: str, *, max_bytes: int, read: bool = True) -> LocalFile:
        """Return a LocalFile for ``rel``. Missing files (or parents) are ``exists=False``."""
        name = rel.rsplit("/", maxsplit=1)[-1]
        try:
            with self.parent_dir(rel) as pfd:
                return _read_regular(rel, name, pfd, max_bytes=max_bytes, read=read)
        except FileNotFoundError:
            return LocalFile(path=rel, exists=False)

    # -- writing -----------------------------------------------------------

    def atomic_write(
        self,
        rel: str,
        data: bytes,
        *,
        expected_sha256: str | None,
        max_bytes: int,
        temp_name: str | None = None,
    ) -> str:
        """Atomically replace ``rel`` with ``data``.

        ``expected_sha256`` is the hash the current on-disk file must still have
        (``None`` means it must not exist).  Returns the temp name used.
        """
        name = rel.rsplit("/", maxsplit=1)[-1]
        temp_name = temp_name or make_temp_name(name)
        with self.parent_dir(rel, create=True) as pfd:
            current = _read_regular(rel, name, pfd, max_bytes=max_bytes, read=True)
            _check_expected(rel, current, expected_sha256)
            mode = 0o600
            if current.exists and current.mode is not None:
                # keep ordinary permission bits, drop setuid/setgid/sticky
                mode = stat.S_IMODE(current.mode) & 0o777
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC
            tfd = os.open(temp_name, flags, 0o600, dir_fd=pfd)
            try:
                try:
                    view = memoryview(data)
                    while view:
                        n = os.write(tfd, view)
                        view = view[n:]
                    os.fchmod(tfd, mode)
                    os.fsync(tfd)
                finally:
                    os.close(tfd)
                # Final revalidation immediately before the rename (narrows TOCTOU).
                again = _read_regular(rel, name, pfd, max_bytes=max_bytes, read=True)
                _check_expected(rel, again, expected_sha256)
                os.replace(temp_name, name, src_dir_fd=pfd, dst_dir_fd=pfd)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(temp_name, dir_fd=pfd)
                raise
            os.fsync(pfd)
        return temp_name

    def remove_temp(self, rel: str, temp_name: str) -> bool:
        """Remove a leftover offgit temp file recorded in a journal. Returns True if removed."""
        if TEMP_MARKER not in temp_name or "/" in temp_name:
            return False
        try:
            with self.parent_dir(rel) as pfd:
                st = os.stat(temp_name, dir_fd=pfd, follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode):
                    return False
                os.unlink(temp_name, dir_fd=pfd)
                return True
        except (FileNotFoundError, UnsafeLocalFile):
            return False


def make_temp_name(name: str) -> str:
    base = name[:120]
    return f".{base}{TEMP_MARKER}{secrets.token_hex(6)}"


def _exists(name: str, dir_fd: int) -> bool:
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _check_expected(rel: str, current: LocalFile, expected: str | None) -> None:
    if expected is None:
        if current.exists:
            raise LocalChangedError(f"{rel}: file appeared while offgit was writing; not replaced")
    elif not current.exists:
        raise LocalChangedError(f"{rel}: file disappeared while offgit was writing; not replaced")
    elif current.sha256 != expected:
        raise LocalChangedError(f"{rel}: file changed while offgit was writing; not replaced")


def _read_regular(rel: str, name: str, pfd: int, *, max_bytes: int, read: bool) -> LocalFile:
    for _attempt in range(3):
        try:
            st = os.stat(name, dir_fd=pfd, follow_symlinks=False)
        except FileNotFoundError:
            return LocalFile(path=rel, exists=False)
        if stat.S_ISLNK(st.st_mode):
            raise UnsafeLocalFile(f"{rel}: is a symlink", code="symlink")
        if stat.S_ISDIR(st.st_mode):
            raise UnsafeLocalFile(f"{rel}: is a directory", code="not_a_file")
        if not stat.S_ISREG(st.st_mode):
            raise UnsafeLocalFile(f"{rel}: is not a regular file", code="special_file")
        if st.st_size > max_bytes:
            raise UnsafeLocalFile(
                f"{rel}: {st.st_size} bytes exceeds the per-file limit of {max_bytes} bytes",
                code="file_too_large",
            )
        if not read:
            return LocalFile(path=rel, exists=True, mode=st.st_mode, nlink=st.st_nlink)
        try:
            fd = os.open(name, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC, dir_fd=pfd)
        except FileNotFoundError:
            continue
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise UnsafeLocalFile(f"{rel}: is a symlink", code="symlink") from exc
            raise
        try:
            before = os.fstat(fd)
            if (before.st_dev, before.st_ino) != (st.st_dev, st.st_ino) or not stat.S_ISREG(
                before.st_mode
            ):
                continue
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = os.read(fd, 1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise UnsafeLocalFile(
                        f"{rel}: exceeds the per-file limit of {max_bytes} bytes",
                        code="file_too_large",
                    )
                chunks.append(chunk)
            after = os.fstat(fd)
        finally:
            os.close(fd)
        if (
            after.st_size != total
            or after.st_mtime_ns != before.st_mtime_ns
            or after.st_ctime_ns != before.st_ctime_ns
        ):
            continue  # modified while reading; retry
        data = b"".join(chunks)
        return LocalFile(
            path=rel,
            exists=True,
            data=data,
            sha256=sha256_hex(data),
            mode=before.st_mode,
            nlink=before.st_nlink,
        )
    raise LocalChangedError(f"{rel}: kept changing while being read; try again")
