"""Content-addressed blob files: ``<data_dir>/blobs/<aa>/<sha256>``.

A blob file is immutable once it is renamed into place.  Inline blobs are
written to a temp file under ``uploads/`` first; streamed uploads append to
``uploads/<sha256>.part`` (resumable, one writer at a time via ``flock``) and
are hashed end to end before the rename.  The database decides which blobs are
live: files without a row are unreferenced uploads that GC removes after a
grace period.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import os
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

from offgit import sizes
from offgit.hashing import is_sha256
from offgit.server.errors import RpcError
from offgit.server.settings import ServerSettings

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        view = view[n:]


def fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def drain(src: IO[bytes], n: int) -> int:
    """Read and discard up to ``n`` bytes; returns how many were read."""
    left = n
    while left:
        chunk = src.read(min(sizes.CHUNK_BYTES, left))
        if not chunk:
            break
        left -= len(chunk)
    return n - left


class BlobStore:
    def __init__(self, settings: ServerSettings) -> None:
        self.root = settings.blobs_dir
        self.uploads = settings.uploads_dir
        self.data_dir = settings.data_dir
        self.reserve_setting = settings.free_space_reserve_bytes

    # ------------------------------------------------------------------ layout

    def path(self, sha: str) -> Path:
        if not is_sha256(sha):
            raise ValueError("invalid blob id")
        return self.root / sha[:2] / sha

    def part_path(self, sha: str) -> Path:
        return self.uploads / f"{sha}.part"

    def ensure_dirs(self) -> None:
        for d in (self.root, self.uploads):
            d.mkdir(mode=0o700, parents=True, exist_ok=True)

    def size_of(self, sha: str) -> int | None:
        try:
            return self.path(sha).stat().st_size
        except FileNotFoundError:
            return None

    def part_offset(self, sha: str) -> int:
        try:
            return self.part_path(sha).stat().st_size
        except FileNotFoundError:
            return 0

    def iter_files(self) -> Iterator[tuple[str, Path]]:
        if not self.root.is_dir():
            return
        for sub in sorted(self.root.iterdir()):
            if not sub.is_dir() or len(sub.name) != 2:
                continue
            for f in sorted(sub.iterdir()):
                if is_sha256(f.name) and f.name[:2] == sub.name:
                    yield f.name, f

    # ------------------------------------------------------------------ space

    def storage(self) -> dict[str, int]:
        self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = os.statvfs(self.data_dir)
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        reserve = self.reserve_setting
        if reserve is None:
            reserve = min(sizes.GIB, total * 5 // 100)
        return {
            "total_bytes": total,
            "free_bytes": free,
            "reserve_bytes": reserve,
            "available_bytes": max(0, free - reserve),
        }

    def require_space(self, needed: int, what: str = "this upload") -> None:
        if needed <= 0:
            return
        st = self.storage()
        if needed > st["available_bytes"]:
            raise RpcError(
                "insufficient_space",
                f"{what} needs {sizes.human_bytes(needed)} but the server only has "
                f"{sizes.human_bytes(st['available_bytes'])} available "
                f"({sizes.human_bytes(st['reserve_bytes'])} is kept free)",
                {"needed_bytes": needed, **st},
            )

    # ------------------------------------------------------------------ reads

    def open(self, sha: str) -> IO[bytes]:
        return open(self.path(sha), "rb")

    def hash_file(self, sha: str) -> tuple[str, int]:
        h = hashlib.sha256()
        n = 0
        with self.open(sha) as fh:
            for chunk in iter(lambda: fh.read(sizes.CHUNK_BYTES), b""):
                h.update(chunk)
                n += len(chunk)
        return h.hexdigest(), n

    def read_verified(self, sha: str, size: int) -> bytes:
        try:
            with self.open(sha) as fh:
                data = fh.read(size + 1)
        except FileNotFoundError as exc:
            raise RpcError("integrity_error", "stored blob file is missing") from exc
        if len(data) != size or hashlib.sha256(data).hexdigest() != sha:
            raise RpcError("integrity_error", "stored blob failed verification")
        return data

    # ------------------------------------------------------------------ writes

    def write_bytes(self, sha: str, data: bytes) -> None:
        """Store verified bytes (no-op when the file is already present)."""
        final = self.path(sha)
        if self.size_of(sha) == len(data):
            return
        self.ensure_dirs()
        tmp = self.uploads / f"{sha}.{secrets.token_hex(4)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC, 0o600)
        try:
            try:
                _write_all(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            self._install(tmp, final)
        except BaseException:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise

    def install_file(self, sha: str, src: Path) -> None:
        """Move a verified private file into place (``src`` is consumed)."""
        self.ensure_dirs()
        self._install(src, self.path(sha))

    def _install(self, src: Path, final: Path) -> None:
        final.parent.mkdir(mode=0o700, exist_ok=True)
        os.replace(src, final)
        fsync_dir(final.parent)

    def receive(self, sha: str, size: int, offset: int, src: IO[bytes]) -> str:
        """Append ``size - offset`` bytes from ``src`` to the upload and install it when complete.

        Returns ``"stored"`` or ``"present"`` (already stored; the bytes are discarded).
        """
        remaining = size - offset
        if self.size_of(sha) == size:
            if drain(src, remaining) != remaining:
                raise RpcError("upload_incomplete", "stream ended early", {"sha256": sha})
            return "present"
        self.ensure_dirs()
        part = self.part_path(sha)
        fd = os.open(part, os.O_RDWR | os.O_CREAT | _O_NOFOLLOW | _O_CLOEXEC, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise RpcError(
                        "server_busy", "another upload of the same content is in progress; retry"
                    ) from exc
                raise
            if self.size_of(sha) == size:  # finished by a concurrent uploader meanwhile
                if drain(src, remaining) != remaining:
                    raise RpcError("upload_incomplete", "stream ended early", {"sha256": sha})
                return "present"
            have = os.fstat(fd).st_size
            if have != offset:
                raise RpcError(
                    "upload_offset_mismatch",
                    f"the server holds {have} bytes of this upload, not {offset}",
                    {"sha256": sha, "offset": have},
                )
            h = hashlib.sha256()
            os.lseek(fd, 0, os.SEEK_SET)
            left = offset
            while left:
                chunk = os.read(fd, min(sizes.CHUNK_BYTES, left))
                if not chunk:
                    break
                h.update(chunk)
                left -= len(chunk)
            os.lseek(fd, offset, os.SEEK_SET)
            left = remaining
            while left:
                chunk = src.read(min(sizes.CHUNK_BYTES, left))
                if not chunk:
                    os.fsync(fd)
                    raise RpcError(
                        "upload_incomplete",
                        "upload stream ended early; it can be resumed",
                        {"sha256": sha, "offset": size - left},
                    )
                h.update(chunk)
                _write_all(fd, chunk)
                left -= len(chunk)
            if h.hexdigest() != sha:
                with contextlib.suppress(OSError):
                    part.unlink()
                raise RpcError(
                    "integrity_error",
                    "uploaded bytes do not match their SHA-256 (file changed while uploading?)",
                    {"sha256": sha},
                )
            os.fsync(fd)
            self._install(part, self.path(sha))
            return "stored"
        finally:
            os.close(fd)

    def remove(self, sha: str) -> bool:
        try:
            self.path(sha).unlink()
        except FileNotFoundError:
            return False
        return True

    def status(self, sha: str) -> dict[str, Any]:
        size = self.size_of(sha)
        return {
            "sha256": sha,
            "present": size is not None,
            "offset": 0 if size is not None else self.part_offset(sha),
        }
