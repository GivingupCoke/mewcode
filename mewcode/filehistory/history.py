# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

MAX_SNAPSHOTS = 100


@dataclass
class Backup:
    backup_path: str
    version: int
    timestamp: float


@dataclass
class Snapshot:
    message_index: int
    user_text: str
    backups: dict[str, Backup] = field(default_factory=dict)
    timestamp: float = 0.0


class FileHistory:

    def __init__(
        self,
        base_dir: str,
        session_id: str,
        *,
        storage_root: str | None = None,
    ) -> None:
        root = (
            Path(storage_root) / "file-history"
            if storage_root is not None
            else Path(base_dir) / ".mewcode" / "file-history"
        )
        self._session_dir = root / session_id
        self._session_dir.mkdir(parents=True, exist_ok=True)
        self._state_path = self._session_dir / "state.json"
        self._tracked: dict[str, int] = {}
        self._snapshots: list[Snapshot] = []
        self._lock = threading.Lock()
        self._load_state()

    def _backup_name(self, file_path: str, version: int) -> str:
        h = hashlib.sha256(file_path.encode()).hexdigest()[:16]
        return f"{h}@v{version}"

    def track_edit(self, path: str) -> None:
        with self._lock:
            abs_path = str(Path(path).resolve())
            ver = self._tracked.get(abs_path, 0)
            new_ver = ver + 1

            try:
                data = Path(abs_path).read_bytes()
                bp = self._session_dir / self._backup_name(abs_path, new_ver)
                bp.write_bytes(data)
            except FileNotFoundError:
                pass

            self._tracked[abs_path] = new_ver
            self._save_state()

    def make_snapshot(self, msg_index: int, user_text: str) -> None:
        with self._lock:
            backups: dict[str, Backup] = {}
            for path, ver in self._tracked.items():
                bp = self._session_dir / self._backup_name(path, ver)
                if not bp.exists():
                    try:
                        data = Path(path).read_bytes()
                        bp.write_bytes(data)
                    except (FileNotFoundError, OSError):
                        pass
                backups[path] = Backup(
                    backup_path=str(bp), version=ver, timestamp=time.time(),
                )

            self._snapshots.append(Snapshot(
                message_index=msg_index,
                user_text=user_text,
                backups=backups,
                timestamp=time.time(),
            ))
            if len(self._snapshots) > MAX_SNAPSHOTS:
                self._snapshots = self._snapshots[-MAX_SNAPSHOTS:]
            self._save_state()

    def get_snapshots(self) -> list[Snapshot]:
        with self._lock:
            return list(self._snapshots)

    def has_snapshots(self) -> bool:
        with self._lock:
            return len(self._snapshots) > 0

    def rewind(self, snapshot_index: int) -> list[str]:
        with self._lock:
            if snapshot_index < 0 or snapshot_index >= len(self._snapshots):
                return []

            target = self._snapshots[snapshot_index]
            changed: list[str] = []

            for file_path, backup in target.backups.items():
                bp = Path(backup.backup_path)
                resolved_backup = bp.resolve(strict=False)
                resolved_session = self._session_dir.resolve(strict=False)
                if not resolved_backup.is_relative_to(resolved_session):
                    continue
                try:
                    backup_data = resolved_backup.read_bytes()
                except FileNotFoundError:
                    fp = Path(file_path)
                    if fp.exists():
                        fp.unlink()
                        changed.append(file_path)
                    continue

                fp = Path(file_path)
                try:
                    current_data = fp.read_bytes()
                except FileNotFoundError:
                    current_data = b""

                if current_data != backup_data:
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_bytes(backup_data)
                    changed.append(file_path)

            self._snapshots = self._snapshots[: snapshot_index + 1]
            for file_path, backup in target.backups.items():
                self._tracked[file_path] = backup.version

            self._save_state()
            return changed

    def _load_state(self) -> None:
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            tracked = raw.get("tracked", {})
            snapshots = raw.get("snapshots", [])
            if not isinstance(tracked, dict) or not isinstance(snapshots, list):
                return
            self._tracked = {str(path): int(version) for path, version in tracked.items()}
            loaded: list[Snapshot] = []
            for item in snapshots[-MAX_SNAPSHOTS:]:
                backups: dict[str, Backup] = {}
                for path, backup in item.get("backups", {}).items():
                    backup_path = Path(str(backup["backup_path"])).resolve(
                        strict=False
                    )
                    if not backup_path.is_relative_to(
                        self._session_dir.resolve(strict=False)
                    ):
                        raise ValueError("history backup path escaped session storage")
                    backups[str(path)] = Backup(
                        backup_path=str(backup_path),
                        version=int(backup["version"]),
                        timestamp=float(backup["timestamp"]),
                    )
                loaded.append(
                    Snapshot(
                        message_index=int(item["message_index"]),
                        user_text=str(item["user_text"]),
                        backups=backups,
                        timestamp=float(item["timestamp"]),
                    )
                )
            self._snapshots = loaded
        except (FileNotFoundError, OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            self._tracked = {}
            self._snapshots = []

    def _save_state(self) -> None:
        state = {
            "tracked": self._tracked,
            "snapshots": [
                {
                    "message_index": snapshot.message_index,
                    "user_text": snapshot.user_text,
                    "timestamp": snapshot.timestamp,
                    "backups": {
                        path: {
                            "backup_path": backup.backup_path,
                            "version": backup.version,
                            "timestamp": backup.timestamp,
                        }
                        for path, backup in snapshot.backups.items()
                    },
                }
                for snapshot in self._snapshots
            ],
        }
        temporary = self._state_path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(state, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(temporary, self._state_path)
