"""Configurable, single-line status information for the line terminal."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


DEFAULT_STATUS_ITEMS = [
    "model",
    "current-dir",
    "context-used",
    "run-state",
    "permissions",
    "approval-mode",
]
VALID_STATUS_ITEMS = frozenset(DEFAULT_STATUS_ITEMS)


@dataclass
class StatusLineConfig:
    items: list[str] = field(default_factory=lambda: list(DEFAULT_STATUS_ITEMS))


def _clean_items(value: Any) -> list[str]:
    if not isinstance(value, list):
        return list(DEFAULT_STATUS_ITEMS)
    result: list[str] = []
    for item in value:
        if isinstance(item, str) and item in VALID_STATUS_ITEMS and item not in result:
            result.append(item)
    return result


def load_statusline_config(path: str | Path | None = None) -> StatusLineConfig:
    config_path = Path(path or (Path.home() / ".mewcode" / "statusline.yaml"))
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return StatusLineConfig()
        return StatusLineConfig(_clean_items(raw.get("items")))
    except (OSError, ValueError, yaml.YAMLError):
        return StatusLineConfig()


def save_statusline_config(
    path: str | Path | None, config: StatusLineConfig
) -> None:
    config_path = Path(path or (Path.home() / ".mewcode" / "statusline.yaml"))
    config_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=f".{config_path.name}.", suffix=".tmp", dir=config_path.parent
    )
    temporary_path = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            yaml.safe_dump({"items": _clean_items(config.items)}, stream, sort_keys=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, config_path)
    finally:
        temporary_path.unlink(missing_ok=True)


class StatusLineConfigSession:
    """Small key-driven editor used by ``/statusline`` and tests."""

    def __init__(self, path: str | Path | None = None, items: list[str] | None = None):
        self.path = Path(path or (Path.home() / ".mewcode" / "statusline.yaml"))
        self.items = _clean_items(items) if items is not None else load_statusline_config(self.path).items
        self.cursor = 0
        self._saved = False

    def preview(self) -> str:
        return " · ".join(self.items)

    def handle_key(self, key: str) -> bool:
        if key == "space":
            if self.items:
                self.items.pop(self.cursor)
                self.cursor = min(self.cursor, max(0, len(self.items) - 1))
            else:
                self.items.append(DEFAULT_STATUS_ITEMS[0])
            return True
        if key in {"left", "right"} and self.items:
            delta = -1 if key == "left" else 1
            target = self.cursor + delta
            if 0 <= target < len(self.items):
                self.items[self.cursor], self.items[target] = (
                    self.items[target],
                    self.items[self.cursor],
                )
                self.cursor = target
            return True
        if key in {"escape", "esc"}:
            return False
        if key in {"enter", "return"}:
            save_statusline_config(self.path, StatusLineConfig(list(self.items)))
            self._saved = True
            return True
        return True


class StatusLine:
    def __init__(
        self,
        *,
        model: str = "",
        current_dir: str = "",
        conversation: Any = None,
        context_window: int = 0,
        run_state: str = "Ready",
        permissions: str = "Workspace",
        approval_mode: str = "Ask for approval",
        items: list[str] | None = None,
        cumulative_input_tokens: int = 0,
        cumulative_output_tokens: int = 0,
    ) -> None:
        self.items = _clean_items(items) if items is not None else list(DEFAULT_STATUS_ITEMS)
        self.model = model
        self.current_dir = current_dir
        self.conversation = conversation
        self.context_window = context_window
        self.run_state = run_state
        self.permissions = permissions
        self.approval_mode = approval_mode

    def _context_percent(self) -> int:
        current = self.conversation.current_tokens() if self.conversation is not None else 0
        return int(current / self.context_window * 100) if self.context_window else 0

    def render(self) -> str:
        values = {
            "model": self.model,
            "current-dir": self.current_dir,
            "context-used": f"Context {self._context_percent()}% used",
            "run-state": self.run_state,
            "permissions": self.permissions,
            "approval-mode": self.approval_mode,
        }
        return " · ".join(values[item] for item in self.items)
