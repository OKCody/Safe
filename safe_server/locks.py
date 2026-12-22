"""OS-level flock heavy-job lock shared across ffmpeg previews, rsync, rclone, and scrub.

Using fcntl.flock ensures locks automatically release if a process crashes
or the Raspberry Pi loses power—preventing wedged future jobs.
"""

from __future__ import annotations

import fcntl
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


class HeavyJobBusyError(RuntimeError):
    """Raised when another heavy I/O or CPU job currently holds the flock."""


@contextmanager
def heavy_job_lock(lock_path: str | Path, *, blocking: bool = False) -> Iterator[int]:
    """Acquire an OS-level flock on lock_path."""
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
    flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        try:
            fcntl.flock(fd, flags)
        except BlockingIOError as exc:
            raise HeavyJobBusyError(f"Heavy-job lock '{path}' is currently held by another process.") from exc
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        yield fd
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)
