# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from __future__ import annotations

import json
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from mewcode.path_security import (
    absolute_path,
    ensure_no_link_components,
    ensure_secure_directory,
    is_link_like,
    secure_atomic_write_text,
    secure_read_text,
    secure_unlink,
)


@dataclass
class MailboxMessage:
    id: str
    from_agent: str
    to_agent: str
    content: str
    summary: str = ""
    message_type: str = "text"  # text | shutdown_request | shutdown_response
    timestamp: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MailboxMessage:
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


class Mailbox:
    def __init__(self, base_dir: str | Path) -> None:
        self._base_dir = absolute_path(base_dir)
        self._root = self._base_dir.parent
        ensure_secure_directory(self._base_dir, root=self._root)

    def _agent_dir(self, agent_id: str) -> Path:
        return self._base_dir / agent_id


    def write(self, agent_id: str, message: MailboxMessage) -> None:
        d = self._agent_dir(agent_id)
        ensure_secure_directory(d, root=self._root)
        filename = f"{message.timestamp:.6f}_{message.id}.json"
        destination = d / filename
        secure_atomic_write_text(
            destination,
            json.dumps(message.to_dict(), ensure_ascii=False),
            root=self._root,
        )

    def read(self, agent_id: str) -> list[MailboxMessage]:
        d = self._agent_dir(agent_id)
        try:
            ensure_no_link_components(d, root=self._root, allow_missing=False)
        except OSError:
            return []
        messages: list[MailboxMessage] = []
        for f in sorted(d.iterdir()):
            if f.suffix != ".json" or is_link_like(f):
                continue
            try:
                data = json.loads(secure_read_text(f, root=self._root))
                messages.append(MailboxMessage.from_dict(data))
            except (OSError, UnicodeError, json.JSONDecodeError, KeyError):
                continue
        return messages

    def consume(self, agent_id: str) -> list[MailboxMessage]:
        d = self._agent_dir(agent_id)
        try:
            ensure_no_link_components(d, root=self._root, allow_missing=False)
        except OSError:
            return []
        messages: list[MailboxMessage] = []
        for f in sorted(d.iterdir()):
            if f.suffix != ".json" or is_link_like(f):
                continue
            try:
                data = json.loads(secure_read_text(f, root=self._root))
                messages.append(MailboxMessage.from_dict(data))
                secure_unlink(f, root=self._root)
            except (OSError, UnicodeError, json.JSONDecodeError, KeyError):
                continue
        return messages

    def broadcast(
        self,
        team_members: list[str],
        message: MailboxMessage,
        exclude: str = "",
    ) -> None:
        for agent_id in team_members:
            if agent_id == exclude:
                continue
            self.write(agent_id, message)


    def cleanup(self, agent_id: str) -> None:
        d = self._agent_dir(agent_id)
        try:
            ensure_no_link_components(d, root=self._root, allow_missing=False)
            for f in d.iterdir():
                secure_unlink(f, root=self._root)
            d.rmdir()
        except FileNotFoundError:
            return

    def cleanup_all(self) -> None:
        try:
            ensure_no_link_components(
                self._base_dir, root=self._root, allow_missing=False
            )
        except OSError:
            return
        for d in self._base_dir.iterdir():
            if d.is_dir() and not is_link_like(d):
                for f in d.iterdir():
                    secure_unlink(f, root=self._root)
                d.rmdir()


def create_message(
    from_agent: str,
    to_agent: str,
    content: str,
    summary: str = "",
    message_type: str = "text",
    metadata: dict[str, Any] | None = None,
) -> MailboxMessage:
    return MailboxMessage(
        id=uuid.uuid4().hex[:12],
        from_agent=from_agent,
        to_agent=to_agent,
        content=content,
        summary=summary,
        message_type=message_type,
        timestamp=time.time(),
        metadata=metadata or {},
    )
