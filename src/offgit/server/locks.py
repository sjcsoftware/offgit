"""Advisory file locks on the server.

Lock order (always acquired in this order, released in reverse) prevents deadlock:

1. ``backup.lock``      exclusive: one backup/prune/restore maintenance job at a time
2. ``maintenance.lock`` shared by RPC processes and backup snapshot creation;
                         exclusive only for ``restore`` and ``migrate``
3. ``blobs.lock``       shared by mutations, uploads, downloads and backup staging;
                         exclusive only while blob files are deleted (pruning, ``gc``)

RPC writes additionally serialize inside SQLite (``BEGIN IMMEDIATE`` + CAS).
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import time
from collections.abc import Iterator
from pathlib import Path


class LockBusy(Exception):
    pass


@contextlib.contextmanager
def flock(path: Path, *, exclusive: bool, timeout: float) -> Iterator[None]:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        deadline = time.monotonic() + timeout
        delay = 0.02
        while True:
            try:
                fcntl.flock(fd, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise LockBusy(path.name) from exc
                time.sleep(delay)
                delay = min(delay * 2, 0.5)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
