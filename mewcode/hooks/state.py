from __future__ import annotations

import os
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import yaml

try:
    import fcntl
except ImportError:  # pragma: no cover - native Windows uses msvcrt.
    fcntl = None

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX uses fcntl.
    msvcrt = None


_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _fallback_lock(path: Path) -> threading.Lock:
    key = os.path.abspath(os.fspath(path))
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


class HookStateStore:
    """Independent, fail-closed persistence for user-approved project Hooks."""

    _VERSION = 1
    _STATE_FIELDS = frozenset({"version", "allowed_hooks"})
    _ENTRY_FIELDS = frozenset(
        {"project_fingerprint", "hook_id", "hook_fingerprint", "decision"}
    )

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path or (Path.home() / ".mewcode" / "hook-state.yaml"))
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    @staticmethod
    def _valid_text(value: Any) -> bool:
        return isinstance(value, str) and bool(value)

    def _read(self) -> tuple[bool, bool, set[tuple[str, str, str]]]:
        if not os.path.lexists(self.path):
            return False, True, set()
        if not self.path.is_file():
            return True, False, set()
        try:
            raw = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError):
            return True, False, set()
        if not isinstance(raw, dict) or set(raw) != self._STATE_FIELDS:
            return True, False, set()
        version = raw.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version != self._VERSION:
            return True, False, set()
        entries = raw.get("allowed_hooks")
        if not isinstance(entries, list):
            return True, False, set()
        allowed: set[tuple[str, str, str]] = set()
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != self._ENTRY_FIELDS:
                return True, False, set()
            project = entry.get("project_fingerprint")
            hook_id = entry.get("hook_id")
            fingerprint = entry.get("hook_fingerprint")
            if not all(self._valid_text(value) for value in (project, hook_id, fingerprint)):
                return True, False, set()
            if entry.get("decision") != "allow":
                return True, False, set()
            allowed.add((project, hook_id, fingerprint))
        return True, True, allowed

    @staticmethod
    def _entries(allowed: set[tuple[str, str, str]]) -> list[dict[str, str]]:
        return [
            {
                "project_fingerprint": project,
                "hook_id": hook_id,
                "hook_fingerprint": fingerprint,
                "decision": "allow",
            }
            for project, hook_id, fingerprint in sorted(allowed)
        ]

    def _write(self, allowed: set[tuple[str, str, str]]) -> bool:
        payload = yaml.safe_dump(
            {"version": self._VERSION, "allowed_hooks": self._entries(allowed)},
            allow_unicode=True,
            sort_keys=False,
        )
        temporary: str | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(
                prefix="hook-state-", suffix=".tmp", dir=self.path.parent
            )
            if os.name != "nt":
                os.chmod(temporary, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            if os.name != "nt":
                os.chmod(self.path, 0o600)
            return True
        except (OSError, UnicodeError):
            return False
        finally:
            if temporary is not None and os.path.exists(temporary):
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    @contextmanager
    def _exclusive_lock(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        if fcntl is not None:
            fd = os.open(
                self.lock_path,
                os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            try:
                os.chmod(self.lock_path, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
            return
        if msvcrt is not None:  # pragma: no cover - native Windows only.
            fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                os.close(fd)
            return
        with _fallback_lock(self.lock_path):
            yield

    def load_allowed(self) -> set[tuple[str, str, str]]:
        _exists, valid, allowed = self._read()
        return allowed if valid else set()

    def is_allowed(
        self, project_fingerprint: str, hook_id: str, hook_fingerprint: str
    ) -> bool:
        return (project_fingerprint, hook_id, hook_fingerprint) in self.load_allowed()

    def allow_always(
        self, project_fingerprint: str, hook_id: str, hook_fingerprint: str
    ) -> bool:
        try:
            with self._exclusive_lock():
                exists, valid, allowed = self._read()
                if exists and not valid:
                    return False
                allowed = {
                    item
                    for item in allowed
                    if item[0] != project_fingerprint or item[1] != hook_id
                }
                allowed.add((project_fingerprint, hook_id, hook_fingerprint))
                return self._write(allowed)
        except OSError:
            return False
