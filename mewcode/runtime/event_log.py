"""JSON Lines event log for non-interactive (``-p``) runs.

Each line is one JSON object with ``seq``, ``ts`` (UTC ISO-8601), ``t_ms`` (time
since the writer opened) and ``type``.  The log records one ``model_call`` per
model request, including cached prompt tokens, plus tool calls, tool results,
approval requests and a ``run_end`` summary, so evaluations can compute cost
and prompt-cache hit rate without parsing terminal output.

The file may contain tool arguments and output, so it is created with mode
0600 and never overwrites an existing path.  Long strings are truncated.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mewcode.permissions import PermissionMode
from mewcode.runtime.events import (
    CompactNotification,
    ErrorEvent,
    HookEvent,
    ModelUsageEvent,
    PermissionRequest,
    RetryEvent,
    RuntimeEvent,
    ToolResultEvent,
    ToolUseEvent,
)

EVENT_LOG_VERSION = 1
MAX_STRING_CHARS = 2000


def _truncate(value: Any, limit: int = MAX_STRING_CHARS) -> Any:
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + f"…[+{len(value) - limit} chars]"
    if isinstance(value, dict):
        return {str(key): _truncate(item, limit) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_truncate(item, limit) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _truncate(str(value), limit)


def _hit_rate(cache_read: int, prompt_tokens: int) -> float | None:
    return cache_read / prompt_tokens if prompt_tokens > 0 else None


class JsonlEventWriter:
    def __init__(self, path: str | Path, *, permission_mode: PermissionMode | str) -> None:
        self.path = Path(path)
        self.permission_mode = PermissionMode(permission_mode)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(self.path, flags, 0o600)
        self._file = os.fdopen(fd, "w", encoding="utf-8", buffering=1)
        self._started = time.monotonic()
        self._seq = 0
        self._model_calls = 0
        self._tool_calls = 0
        self._tool_errors = 0
        self._usage = {
            "input_tokens": 0,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "output_tokens": 0,
            "prompt_tokens": 0,
        }
        self._closed = False

    def _emit(self, record: dict[str, Any]) -> None:
        if self._closed:
            return
        line = {
            "seq": self._seq,
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "t_ms": round((time.monotonic() - self._started) * 1000),
            **record,
        }
        self._seq += 1
        self._file.write(json.dumps(line, ensure_ascii=False) + "\n")
        self._file.flush()

    def start(
        self,
        *,
        model: str,
        provider: str,
        workspace: str,
        sandbox_backend: str,
        sandbox_enforced: bool,
    ) -> None:
        self._emit(
            {
                "type": "run_start",
                "version": EVENT_LOG_VERSION,
                "model": model,
                "provider": provider,
                "permission_mode": self.permission_mode.value,
                "workspace": workspace,
                "sandbox_backend": sandbox_backend,
                "sandbox_enforced": sandbox_enforced,
            }
        )

    def write_event(self, event: RuntimeEvent) -> None:
        record = self._record(event)
        if record is not None:
            self._emit(record)

    def _record(self, event: RuntimeEvent) -> dict[str, Any] | None:
        if isinstance(event, ModelUsageEvent):
            self._model_calls += 1
            prompt = event.input_tokens + event.cache_read + event.cache_creation
            self._usage["input_tokens"] += event.input_tokens
            self._usage["cache_read_tokens"] += event.cache_read
            self._usage["cache_creation_tokens"] += event.cache_creation
            self._usage["output_tokens"] += event.output_tokens
            self._usage["prompt_tokens"] += prompt
            return {
                "type": "model_call",
                "index": self._model_calls,
                "input_tokens": event.input_tokens,
                "cache_read_tokens": event.cache_read,
                "cache_creation_tokens": event.cache_creation,
                "output_tokens": event.output_tokens,
                "prompt_tokens": prompt,
                "cache_hit_rate": _hit_rate(event.cache_read, prompt),
            }
        if isinstance(event, ToolUseEvent):
            self._tool_calls += 1
            return {
                "type": "tool_call",
                "tool_id": event.tool_id,
                "tool_name": event.tool_name,
                "arguments": _truncate(event.arguments),
            }
        if isinstance(event, ToolResultEvent):
            if event.is_error:
                self._tool_errors += 1
            return {
                "type": "tool_result",
                "tool_id": event.tool_id,
                "tool_name": event.tool_name,
                "is_error": event.is_error,
                "elapsed_s": round(event.elapsed, 3),
                "output_chars": len(event.output),
                "output_truncated": len(event.output) > MAX_STRING_CHARS,
                "output": _truncate(event.output),
            }
        if isinstance(event, PermissionRequest):
            # Imported lazily: the runtime agent module is heavy.
            from mewcode.langgraph_runtime.agent import noninteractive_permission_response

            return {
                "type": "permission_request",
                "tool_name": event.tool_name,
                "description": _truncate(event.description),
                "auto_response": noninteractive_permission_response(self.permission_mode).value,
            }
        if isinstance(event, CompactNotification):
            return {
                "type": "compaction",
                "before_tokens": event.before_tokens,
                "message": _truncate(event.message),
            }
        if isinstance(event, RetryEvent):
            return {"type": "retry", "reason": _truncate(event.reason), "wait_s": event.wait}
        if isinstance(event, ErrorEvent):
            return {"type": "error", "message": _truncate(event.message)}
        if isinstance(event, HookEvent):
            return {
                "type": "hook",
                "hook_id": event.hook_id,
                "event": event.event,
                "success": event.success,
            }
        return None

    def finish(self, *, status: str, error: str | None = None) -> None:
        if self._closed:
            return
        self._emit(
            {
                "type": "run_end",
                "status": status,
                "error": _truncate(error) if error else None,
                "duration_ms": round((time.monotonic() - self._started) * 1000),
                "model_calls": self._model_calls,
                "tool_calls": self._tool_calls,
                "tool_errors": self._tool_errors,
                "usage": dict(self._usage),
                "cache_hit_rate": _hit_rate(
                    self._usage["cache_read_tokens"], self._usage["prompt_tokens"]
                ),
            }
        )
        self._closed = True
        self._file.close()


__all__ = ["EVENT_LOG_VERSION", "JsonlEventWriter"]
