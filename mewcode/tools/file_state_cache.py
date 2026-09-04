# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com

from __future__ import annotations

from pathlib import Path
import threading


class FileStateCache:
    """Tracks which files have been read, enforcing read-before-edit.

    Stores { absolute_path: mtime_ns } after each successful read/edit/write.
    EditFile and WriteFile check the cache before proceeding:
      - Gate 1: file must have been read (present in cache).
      - Gate 2: file must not have been modified since the read (mtime_ns matches).
    """

    def __init__(self) -> None:
        self._cache: dict[str, int] = {}
        self._lock = threading.RLock()

    def clone(self) -> "FileStateCache":
        """Return an independent snapshot of the current cache."""
        cloned = FileStateCache()
        with self._lock:
            cloned._cache = dict(self._cache)
        return cloned

    def record(self, path: str, mtime_ns: int) -> None:
        """Record a file's observed mtime after a successful read."""
        with self._lock:
            self._cache[path] = mtime_ns

    def check(self, path: str) -> tuple[bool, str]:
        """Check whether the file is safe to edit/write.

        Returns (ok, error_message). If ok is True, error_message is empty.
        """
        with self._lock:
            cached_mtime_ns = self._cache.get(path)
        if cached_mtime_ns is None:
            return False, "Error: file has not been read yet. Read it first before editing."

        try:
            current_mtime_ns = Path(path).stat().st_mtime_ns
        except OSError:
            # File may have been deleted; allow the write to proceed
            # (WriteFile will create it, EditFile will fail on its own).
            return True, ""

        if current_mtime_ns != cached_mtime_ns:
            return False, "Error: file has been modified since last read. Read it again before editing."

        return True, ""

    def update(self, path: str) -> None:
        """Refresh mtime after a successful edit/write without reading content."""
        try:
            mtime_ns = Path(path).stat().st_mtime_ns
            with self._lock:
                self._cache[path] = mtime_ns
        except OSError:
            # If we can't stat it, just remove the stale entry.
            with self._lock:
                self._cache.pop(path, None)
