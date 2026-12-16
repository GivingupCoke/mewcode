"""Team-local SQLite transactions. Never hold one across an await or a handler."""

from __future__ import annotations

import logging
import os
import sqlite3
import stat
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from mewcode.locking import SidecarLock
from mewcode.path_security import (
    UnconfirmedWriteError,
    absolute_path,
    ensure_secure_directory,
    is_link_like,
    secure_atomic_write_text,
    sync_directory,
)

DATABASE_NAME = "team.sqlite"
_SCHEMA_VERSION = 2
_SCHEMA = """
CREATE TABLE team_plan (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    board_id TEXT NOT NULL, next_id INTEGER NOT NULL, plan TEXT NOT NULL
);
CREATE TABLE tasks (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL,
    assignee TEXT NOT NULL, version INTEGER NOT NULL, operation_key TEXT NOT NULL,
    details TEXT NOT NULL
);
CREATE UNIQUE INDEX task_creation ON tasks(operation_key) WHERE operation_key <> '';
CREATE TABLE task_dependencies (
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    direction TEXT NOT NULL, position INTEGER NOT NULL, other_id TEXT NOT NULL,
    PRIMARY KEY(task_id, direction, position)
);
CREATE TABLE operations (
    kind TEXT NOT NULL, key TEXT NOT NULL, digest TEXT NOT NULL,
    task_id TEXT, version INTEGER, output TEXT, PRIMARY KEY(kind, key)
);
CREATE TABLE recipients (recipient TEXT PRIMARY KEY);
CREATE TABLE messages (
    recipient TEXT NOT NULL REFERENCES recipients(recipient) ON DELETE CASCADE,
    id TEXT NOT NULL, timestamp REAL NOT NULL, payload TEXT NOT NULL,
    claim TEXT, PRIMARY KEY(recipient, id)
);
CREATE INDEX inbox ON messages(recipient, timestamp, id);
CREATE INDEX claimed_batch ON messages(claim) WHERE claim IS NOT NULL;
CREATE TABLE deliveries (
    recipient TEXT NOT NULL REFERENCES recipients(recipient) ON DELETE CASCADE,
    id TEXT NOT NULL, PRIMARY KEY(recipient, id)
);
"""


class TeamReplacedError(OSError):
    """The open handle belongs to a different generation of this team."""


class CommitError(UnconfirmedWriteError):
    """SQLite could not confirm the outcome of COMMIT."""


@dataclass
class _Transaction:
    path: Path
    instance_id: str
    connection: sqlite3.Connection
    callbacks: list[Callable[[], None]] = field(default_factory=list)


# Store and mailbox handles can be opened independently for the same team.
_active: ContextVar[_Transaction | None] = ContextVar("team_transaction", default=None)


class TeamDatabase:
    def __init__(self, path: str | Path, *, legacy_board: Path | None = None) -> None:
        self.path = absolute_path(path)
        self._legacy_board = absolute_path(legacy_board) if legacy_board is not None else None
        if self._legacy_board is not None and self._legacy_board.parent != self.path.parent:
            raise ValueError("The legacy board must be beside its database")
        root = self.path.parent
        if any(is_link_like(p) for p in self.path.parents):
            raise OSError(f"Unsafe team directory: {root}")
        ensure_secure_directory(root, root=root, durable=True)
        active = _active.get()
        if active is not None and active.path == self.path:
            self._instance_id = active.instance_id
            return
        # Switching to WAL needs an exclusive lock before BEGIN can serialize
        # writers. Only coordinate opening/migration, never routine transactions.
        with SidecarLock(root / ".migration.lock", root=root, timeout=30):
            self._instance_id = self._open_or_migrate()

    def _open_or_migrate(self) -> str:
        root = self.path.parent
        if self.path.name == DATABASE_NAME:
            marker = root / ".legacy-imported"
            sources = (root / "tasks.json", root / "mailbox")
        else:
            marker = root / f".{self.path.name}.legacy-imported"
            sources = (self._legacy_board,) if self._legacy_board is not None else ()
        imported = os.path.lexists(marker)
        if imported and not self.path.exists():
            raise OSError("Missing team database, restore it before opening this team")
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with self._connection() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                if imported:
                    raise OSError("Empty team database, restore it before opening this team")
                sync_directory(root, root=root)
                if conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                    raise OSError("Team database requires SQLite WAL support")
                conn.execute("BEGIN IMMEDIATE")
                self._initialize(conn)
            elif version == 1:
                conn.execute("BEGIN IMMEDIATE")
            elif version != _SCHEMA_VERSION:
                raise ValueError(f"Unsupported team database version: {self.path}")
            if version < 2:
                # A board reset changes board_id. Only a new database changes instance_id.
                conn.execute("ALTER TABLE team_plan ADD COLUMN instance_id TEXT NOT NULL DEFAULT ''")
                conn.execute("UPDATE team_plan SET instance_id=?", (uuid.uuid4().hex,))
                conn.execute("CREATE INDEX deliveries_by_id ON deliveries(id, recipient)")
                conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
                conn.commit()
            identity = self._identity(conn)
        # If the database is later lost, never resurrect old tasks and messages.
        if not imported and any(source.exists() for source in sources):
            secure_atomic_write_text(marker, self.path.name + "\n", root=root, durable=True)
        return identity

    @staticmethod
    def _identity(conn: sqlite3.Connection) -> str:
        row = conn.execute("SELECT instance_id FROM team_plan WHERE singleton=1").fetchone()
        if not row or not isinstance(row[0], str) or not row[0]:
            raise OSError("Missing team database identity")
        return row[0]

    def _check_identity(self, identity: str) -> None:
        if identity != self._instance_id:
            raise TeamReplacedError("Team database was replaced. Reopen the team before continuing.")

    def _initialize(self, conn: sqlite3.Connection) -> None:
        from mewcode.teams.legacy import import_team

        # executescript can implicitly commit a pending transaction.
        for statement in _SCHEMA.split(";"):
            if statement.strip():
                conn.execute(statement)
        conn.execute("INSERT INTO team_plan VALUES(1, ?, 1, '{}')", (uuid.uuid4().hex,))
        if self.path.name == DATABASE_NAME:
            import_team(conn, self.path.parent)
        elif self._legacy_board is not None:
            from mewcode.teams.legacy import import_board

            import_board(conn, self._legacy_board)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        if any(is_link_like(p) for p in self.path.parents):
            raise OSError(f"Unsafe team directory: {self.path.parent}")
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = self.path.with_name(self.path.name + suffix)
            try:
                info = path.lstat()
            except FileNotFoundError:
                if not suffix:
                    raise
                continue
            # SQLite removes transient files when the last connection closes.
            if suffix and not info.st_nlink and not os.path.lexists(path):
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or is_link_like(path):
                raise OSError(f"Unsafe team database file: {path}")
            if not suffix and os.name != "nt" and stat.S_IMODE(info.st_mode) != 0o600:
                path.chmod(0o600)
        before = self.path.lstat()
        with closing(
            sqlite3.connect(
                self.path.as_uri() + "?mode=rw",
                uri=True,
                isolation_level=None,
            )
        ) as conn:
            if not os.path.samestat(before, self.path.lstat()):
                raise OSError(f"Team database changed while opening: {self.path}")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=FULL")
            yield conn

    @contextmanager
    def transaction(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        """Join an enclosing synchronous tool transaction, or own the commit."""
        active = _active.get()
        if active is not None:
            if active.path != self.path:
                raise ValueError("Cannot mix teams in one transaction")
            self._check_identity(active.instance_id)
            yield active.connection
            return

        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            self._check_identity(self._identity(conn))
            transaction = _Transaction(self.path, self._instance_id, conn)
            token = _active.set(transaction)
            try:
                yield conn
                try:
                    conn.commit()
                except sqlite3.Error as exc:
                    raise CommitError(str(exc)) from exc
            finally:
                _active.reset(token)
                # Closing an uncommitted connection rolls back even on cancellation.
        for callback in transaction.callbacks:
            try:
                callback()
            except Exception:
                logging.getLogger(__name__).exception("Failed to wake teammate after commit")

    def after_commit(self, callback: Callable[[], None]) -> None:
        active = _active.get()
        if active is None:
            callback()
        elif active.path == self.path:
            self._check_identity(active.instance_id)
            active.callbacks.append(callback)
        else:
            raise ValueError("Cannot schedule a wakeup for a different team")

    def board_id(self) -> str:
        with self.transaction(write=False) as conn:
            return conn.execute("SELECT board_id FROM team_plan").fetchone()[0]

    def result(self, kind: str, key: str, digest: str) -> str | None:
        with self.transaction(write=False) as conn:
            row = conn.execute(
                "SELECT digest, output FROM operations WHERE kind=? AND key=?", (kind, key)
            ).fetchone()
            if row is None:
                return None
            if row[0] != digest:
                raise ValueError(f"{kind} key already used with different arguments or actor.")
            return row[1]

    def record_result(self, kind: str, key: str, digest: str, output: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO operations(kind, key, digest, output) VALUES(?, ?, ?, ?)",
                (kind, key, digest, output),
            )
