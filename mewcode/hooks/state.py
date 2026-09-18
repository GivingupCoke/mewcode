from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeGuard

import yaml

from mewcode.path_security import (
    absolute_path,
    ensure_secure_directory,
    is_link_like,
    secure_atomic_write_text,
    secure_read_text,
)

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
        self.path = absolute_path(
            path or (Path.home() / ".mewcode" / "hook-state.yaml")
        )
        self._root = absolute_path(Path.home() if path is None else self.path.parent)
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    @staticmethod
    def _valid_text(value: Any) -> TypeGuard[str]:
        return isinstance(value, str) and bool(value)

    def _read(self) -> tuple[bool, bool, set[tuple[str, str, str]]]:
        if not os.path.lexists(self.path):
            return False, True, set()
        try:
            raw = yaml.safe_load(secure_read_text(self.path, root=self._root))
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
            if not (
                self._valid_text(project)
                and self._valid_text(hook_id)
                and self._valid_text(fingerprint)
            ):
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
        try:
            secure_atomic_write_text(self.path, payload, root=self._root)
            return True
        except (OSError, UnicodeError):
            return False

    @contextmanager
    def _exclusive_lock(self):
        ensure_secure_directory(self.lock_path.parent, root=self._root)
        if is_link_like(self.lock_path):
            raise OSError(f"hook state lock cannot be a link: {self.lock_path}")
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
