"""A cross-process exclusive lock on a file (Windows + POSIX). The OS releases it when its owner dies, so a crash leaves
no stale lock behind."""

from __future__ import annotations

import errno
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

if os.name == "nt":
    import msvcrt
else:
    import fcntl


@contextmanager
def exclusive_file_lock(lock_path: Path, *, timeout_sec: float | None = None) -> Iterator[None]:
    """Hold the lock of `lock_path`, waiting forever when `timeout_sec` is None; TimeoutError past it."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = None if timeout_sec is None else time.monotonic() + max(0.0, timeout_sec)
    with lock_path.open("a+") as handle:
        # Windows locks byte zero, including past EOF. LK_LOCK has a finite wait.
        handle.seek(0)

        while True:
            try:
                if os.name == "nt":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    flags = fcntl.LOCK_EX if deadline is None else fcntl.LOCK_EX | fcntl.LOCK_NB
                    fcntl.flock(handle.fileno(), flags)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out acquiring file lock for {lock_path}") from exc
                time.sleep(0.01)
        try:
            yield
        finally:
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
