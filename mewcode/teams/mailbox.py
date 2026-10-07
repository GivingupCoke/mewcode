# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from __future__ import annotations

import json
import time
import uuid
import shutil
from contextlib import contextmanager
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
    secure_move,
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
        if not isinstance(data, dict):
            raise ValueError("Mailbox message must be an object")
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


class MailboxBatch(list[MailboxMessage]):
    """Claimed messages stay recoverable until the handler confirms success."""

    def __init__(self, root: Path) -> None:
        super().__init__()
        self._root = root
        self._claimed: list[tuple[Path, Path]] = []

    def acknowledge(self) -> None:
        while self._claimed:
            _, claimed = self._claimed[0]
            secure_unlink(claimed, root=self._root)
            self._claimed.pop(0)

    def retry(self) -> None:
        while self._claimed:
            original, claimed = self._claimed[0]
            secure_move(claimed, original, root=self._root, exclusive=True)
            self._claimed.pop(0)


@contextmanager
def consume_messages(mailbox, agent_id: str):
    batch = mailbox.consume(agent_id)
    try:
        yield batch
    except BaseException:
        if isinstance(batch, MailboxBatch):
            batch.retry()
        raise
    else:
        if isinstance(batch, MailboxBatch):
            batch.acknowledge()


class Mailbox:
    def __init__(self, base_dir: str | Path) -> None:
        self._base_dir = absolute_path(base_dir)
        self._root = self._base_dir.parent
        self._consumer_id = uuid.uuid4().hex
        ensure_secure_directory(self._base_dir, root=self._root)

    def _agent_dir(self, agent_id: str) -> Path:
        if not agent_id or agent_id in {".", ".."} or "/" in agent_id or "\\" in agent_id:
            raise ValueError("agent id must be one path component")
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
            overwrite=False,
        )

    def read(self, agent_id: str) -> list[MailboxMessage]:
        d = self._agent_dir(agent_id)
        try:
            ensure_no_link_components(d, root=self._root, allow_missing=False)
        except OSError:
            return []
        messages: list[MailboxMessage] = []
        for f in sorted(d.iterdir()):
            if f.suffix != ".json" or is_link_like(f) or not f.is_file():
                continue
            try:
                data = json.loads(secure_read_text(f, root=self._root))
                messages.append(MailboxMessage.from_dict(data))
            except (OSError, UnicodeError, ValueError, KeyError, TypeError):
                continue
        return messages

    def consume(self, agent_id: str) -> MailboxBatch:
        d = self._agent_dir(agent_id)
        try:
            ensure_no_link_components(d, root=self._root, allow_missing=False)
        except OSError:
            return MailboxBatch(self._root)
        messages = MailboxBatch(self._root)
        try:
            for f in sorted(d.iterdir()):
                if f.suffix != ".json" or is_link_like(f) or not f.is_file():
                    continue
                processing = d / ".processing" / self._consumer_id
                ensure_secure_directory(processing, root=self._root)
                claimed = processing / f"{uuid.uuid4().hex}_{f.name}"
                try:
                    # Rename arbitrates consumers before either one reads the file.
                    secure_move(f, claimed, root=self._root)
                except FileNotFoundError:
                    continue
                try:
                    data = json.loads(secure_read_text(claimed, root=self._root))
                    message = MailboxMessage.from_dict(data)
                except (OSError, UnicodeError, ValueError, KeyError, TypeError):
                    secure_move(claimed, f, root=self._root, exclusive=True)
                    continue
                messages.append(message)
                messages._claimed.append((f, claimed))
        except BaseException:
            messages.retry()
            raise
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
            shutil.rmtree(d)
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
                self.cleanup(d.name)


def create_message(
    from_agent: str,
    to_agent: str,
    content: str,
    summary: str = "",
    message_type: str = "text",
    metadata: dict[str, Any] | None = None,
) -> MailboxMessage:
    return MailboxMessage(
        id=uuid.uuid4().hex,
        from_agent=from_agent,
        to_agent=to_agent,
        content=content,
        summary=summary,
        message_type=message_type,
        timestamp=time.time(),
        metadata=metadata or {},
    )
