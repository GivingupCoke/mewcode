from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from mewcode.locking import SidecarLock
from mewcode.runtime.tool_journal import derived_id
from mewcode.path_security import absolute_path
from mewcode.teams.database import DATABASE_NAME, TeamDatabase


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
    # Set when the message is one effect of an idempotent operation; its id is
    # then derived from the operation's key, and the mailbox keeps a record of
    # its delivery after it is consumed (see Mailbox.delivered).
    operation_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MailboxMessage:
        if not isinstance(data, dict):
            raise ValueError("Mailbox message must be an object")
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


_OPERATION_MESSAGE_ID = re.compile(r"[0-9a-f]{32}")


def operation_message_id(operation_key: str, *parts: str) -> str:
    """The id of one message an operation sends (one per purpose and recipient).

    Repeating the operation gives the same ids, so its messages are not
    delivered twice.
    """
    return derived_id(operation_key, "mailbox", *parts)


def _is_operation_message(message: MailboxMessage) -> bool:
    return bool(message.operation_key) and bool(_OPERATION_MESSAGE_ID.fullmatch(message.id))


def _enqueue(conn: sqlite3.Connection, agent: str, message: MailboxMessage) -> bool:
    if _is_operation_message(message):
        inserted = conn.execute(
            "INSERT INTO deliveries VALUES(?, ?) ON CONFLICT DO NOTHING", (agent, message.id)
        )
        if not inserted.rowcount:
            return False
    inserted = conn.execute(
        "INSERT INTO messages(recipient,id,timestamp,payload) VALUES(?,?,?,?) "
        "ON CONFLICT(recipient,id) DO NOTHING",
        (agent, message.id, message.timestamp, json.dumps(message.to_dict(), ensure_ascii=False)),
    )
    if not inserted.rowcount:
        raise FileExistsError(f"Message already exists: {message.id}")
    return True


class MailboxBatch(list[MailboxMessage]):
    """Hold only the recipient lock while the handler saves its checkpoint."""

    def __init__(self, db: TeamDatabase) -> None:
        super().__init__()
        self._db = db
        self._lock: SidecarLock | None = None
        self._claim = uuid.uuid4().hex

    def acknowledge(self) -> None:
        self._finish("DELETE FROM messages WHERE claim=?")

    def retry(self) -> None:
        self._finish("UPDATE messages SET claim=NULL WHERE claim=?")

    def _finish(self, statement: str) -> None:
        lock, self._lock = self._lock, None
        if lock is None:
            return
        try:
            with self._db.transaction() as conn:
                conn.execute(statement, (self._claim,))
        finally:
            lock.close()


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


def _validate_agent(agent_id: str) -> None:
    if not agent_id or agent_id in {".", ".."} or "/" in agent_id or "\\" in agent_id:
        raise ValueError("agent id must be one path component")


class Mailbox:
    def __init__(self, base_dir: str | Path | TeamDatabase) -> None:
        if isinstance(base_dir, TeamDatabase):
            self.db = base_dir
        else:
            path = absolute_path(base_dir)
            root = path.parent if path.name == "mailbox" else path
            self.db = TeamDatabase(root / DATABASE_NAME)

    def write(self, agent_id: str, message: MailboxMessage) -> bool:
        """Deduplicate operation messages even after the payload is consumed."""
        _validate_agent(agent_id)
        with self.db.transaction() as conn:
            conn.execute("INSERT OR IGNORE INTO recipients VALUES(?)", (agent_id,))
            return _enqueue(conn, agent_id, message)

    def delivery_recipients(self, message_id: str) -> set[str]:
        """Evidence of individual deliveries, not necessarily the full broadcast."""
        with self.db.transaction(write=False) as conn:
            return {row[0] for row in conn.execute(
                "SELECT recipient FROM deliveries WHERE id=?", (message_id,)
            )}

    def delivered(self, agent_id: str, message_id: str) -> bool | None:
        """An absent or cleaned-up inbox cannot prove non-delivery."""
        _validate_agent(agent_id)
        if not _OPERATION_MESSAGE_ID.fullmatch(message_id):
            raise ValueError("not an operation message id")
        with self.db.transaction(write=False) as conn:
            row = conn.execute(
                "SELECT EXISTS(SELECT 1 FROM deliveries WHERE recipient=? AND id=?) "
                "FROM recipients WHERE recipient=?",
                (agent_id, message_id, agent_id),
            ).fetchone()
            return bool(row[0]) if row else None

    def _consumer_lock(self, agent_id: str) -> SidecarLock | None:
        # An OS lock dies with the consumer. A new owner can immediately reclaim
        # pending rows without a clock-based lease or a long SQLite transaction.
        root = self.db.path.parent
        name = derived_id(agent_id, "consumer")
        lock = SidecarLock(root / ".consumers" / name, root=root, timeout=0)
        try:
            return lock.acquire()
        except TimeoutError:
            return None

    def _messages(self, agent_id: str, *, consume: bool) -> MailboxBatch:
        _validate_agent(agent_id)
        with self.db.transaction(write=False) as conn:
            if not conn.execute(
                "SELECT 1 FROM messages WHERE recipient=? LIMIT 1", (agent_id,)
            ).fetchone():
                return MailboxBatch(self.db)
        lock = self._consumer_lock(agent_id)
        if lock is None and consume:
            return MailboxBatch(self.db)
        batch = MailboxBatch(self.db)
        try:
            with self.db.transaction(write=consume) as conn:
                # Holding the lock proves any prior claim was abandoned.
                rows = conn.execute(
                    "SELECT payload FROM messages WHERE recipient=? AND (? OR claim IS NULL) "
                    "ORDER BY timestamp, id",
                    (agent_id, lock is not None),
                )
                batch.extend(MailboxMessage.from_dict(json.loads(row[0])) for row in rows)
                if consume and batch:
                    conn.execute(
                        "UPDATE messages SET claim=? WHERE recipient=?", (batch._claim, agent_id)
                    )
            if consume and batch:
                batch._lock, lock = lock, None  # Transfer ownership until acknowledgement.
            return batch
        finally:
            if lock is not None:
                lock.close()

    def read(self, agent_id: str) -> list[MailboxMessage]:
        return list(self._messages(agent_id, consume=False))

    def consume(self, agent_id: str) -> MailboxBatch:
        return self._messages(agent_id, consume=True)

    def broadcast(
        self,
        team_members: list[str],
        message: MailboxMessage,
        exclude: str = "",
    ) -> None:
        with self.db.transaction():
            for agent_id in team_members:
                if agent_id != exclude:
                    self.write(agent_id, message)

    def cleanup(self, agent_id: str) -> None:
        _validate_agent(agent_id)
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM recipients WHERE recipient=?", (agent_id,))

    def cleanup_all(self) -> None:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM recipients")


def create_message(
    from_agent: str,
    to_agent: str,
    content: str,
    summary: str = "",
    message_type: str = "text",
    metadata: dict[str, Any] | None = None,
    *,
    message_id: str | None = None,
    operation_key: str = "",
) -> MailboxMessage:
    """A new message; an operation message passes its derived id and key."""
    if operation_key and not (message_id and _OPERATION_MESSAGE_ID.fullmatch(message_id)):
        raise ValueError("an operation message needs a derived 32-hex id")
    return MailboxMessage(
        id=message_id or uuid.uuid4().hex,
        from_agent=from_agent,
        to_agent=to_agent,
        content=content,
        summary=summary,
        message_type=message_type,
        timestamp=time.time(),
        metadata=metadata or {},
        operation_key=operation_key,
    )
