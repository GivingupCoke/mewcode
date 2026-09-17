"""Bounded cross-platform lock acquisition helpers."""

from __future__ import annotations

import errno
import os
import time

DEFAULT_LOCK_TIMEOUT = 3.0
_POLL_INTERVAL = 0.05


def acquire_file_lock(
    fd: int,
    *,
    exclusive: bool = True,
    timeout: float = DEFAULT_LOCK_TIMEOUT,
) -> None:
    deadline = time.monotonic() + max(0.0, timeout)
    if os.name == "nt":  # pragma: no cover - exercised on native Windows.
        import msvcrt

        mode = msvcrt.LK_NBLCK
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, mode, 1)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("timed out acquiring file lock")
                time.sleep(_POLL_INTERVAL)

    import fcntl

    mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    while True:
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
            return
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                raise
            if time.monotonic() >= deadline:
                raise TimeoutError("timed out acquiring file lock") from exc
            time.sleep(_POLL_INTERVAL)


def release_file_lock(fd: int) -> None:
    if os.name == "nt":  # pragma: no cover - exercised on native Windows.
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return

    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)
