"""One-time, read-only import of an offline team's original files."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from mewcode.path_security import is_link_like, secure_read_text
from mewcode.teams.mailbox import MailboxMessage, _OPERATION_MESSAGE_ID, _enqueue
from mewcode.teams.shared_task import SharedTask, TeamPlan, UpdateReceipt, _write_task


def _entries(directory: Path) -> list[Path]:
    if is_link_like(directory):
        raise OSError(f"Unsafe legacy mailbox: {directory}")
    if not directory.exists():
        return []
    entries = sorted(directory.iterdir())
    for entry in entries:
        if is_link_like(entry):
            raise OSError(f"Unsafe legacy mailbox entry: {entry}")
    return entries


def _import_mailbox(conn: sqlite3.Connection, root: Path) -> None:
    for inbox in _entries(root / "mailbox"):
        if not inbox.is_dir():
            continue
        agent = inbox.name
        conn.execute("INSERT INTO recipients VALUES(?)", (agent,))
        for receipt in _entries(inbox / ".delivered"):
            if receipt.is_file() and _OPERATION_MESSAGE_ID.fullmatch(receipt.name):
                conn.execute("INSERT INTO deliveries VALUES(?, ?)", (agent, receipt.name))
        # A crash during return can leave both names for the same message.
        pending = _entries(inbox)
        for consumer in _entries(inbox / ".processing"):
            if consumer.is_dir() and _OPERATION_MESSAGE_ID.fullmatch(consumer.name):
                pending.extend(_entries(consumer))
        for path in pending:
            if path.suffix != ".json" or not path.is_file():
                continue
            message = MailboxMessage.from_dict(json.loads(secure_read_text(path, root=root)))
            try:
                _enqueue(conn, agent, message)
            except FileExistsError:
                row = conn.execute(
                    "SELECT payload FROM messages WHERE recipient=? AND id=?", (agent, message.id)
                ).fetchone()
                if not row or json.loads(row[0]) != message.to_dict():
                    raise


def import_board(conn: sqlite3.Connection, path: Path) -> None:
    root = path.parent
    if is_link_like(path):
        raise OSError(f"Unsafe legacy task board: {path}")
    if path.exists():
        data = json.loads(secure_read_text(path, root=root))
        next_id = int(data.get("next_id", 1))
        for raw in data.get("tasks", []):
            task = SharedTask.from_dict(raw)
            _write_task(conn, task, insert=True)
            if task.id.isdecimal():
                next_id = max(next_id, int(task.id) + 1)
        plan = TeamPlan.from_dict(data.get("plan") or {})
        conn.execute(
            "UPDATE team_plan SET board_id=coalesce(?,board_id), next_id=?, plan=?",
            (data.get("board_id") or None, next_id, json.dumps(plan.to_dict())),
        )
        for key, raw in data.get("updates", {}).items():
            receipt = UpdateReceipt(**raw)
            conn.execute(
                "INSERT INTO operations VALUES('TaskUpdate', ?, ?, ?, ?, ?)",
                (key, receipt.digest, receipt.task_id, receipt.version, receipt.output),
            )


def import_team(conn: sqlite3.Connection, root: Path) -> None:
    import_board(conn, root / "tasks.json")
    _import_mailbox(conn, root)
