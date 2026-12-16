"""Verify Linux directory sync ordering and failures at the publication boundary."""

from __future__ import annotations

import os
import stat

import pytest

from mewcode.teams.mailbox import Mailbox, create_message, operation_message_id
from mewcode.teams.shared_task import SharedTaskStore

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX directory file descriptors")


def _message():
    return create_message(
        "lead", "worker", "work", message_id=operation_message_id("op", "send"),
        operation_key="op",
    )


class _SyncLog:
    def __init__(self, monkeypatch):
        original = os.fsync
        self.events = []
        self.fail_at = None

        def fsync(fd):
            info = os.fstat(fd)
            if stat.S_ISDIR(info.st_mode):
                self.events.append(info.st_ino)
                if info.st_ino == self.fail_at:
                    raise OSError("simulated directory sync failure")
            else:
                self.events.append("file")
            original(fd)

        monkeypatch.setattr(os, "fsync", fsync)

    def expect(self, *paths):
        expected = ["file" if path == "file" else path.stat().st_ino for path in paths]
        assert self.events == expected
        self.events.clear()


def test_database_persists_new_directories_and_name(tmp_path, monkeypatch):
    log = _SyncLog(monkeypatch)
    root = tmp_path / "new" / "team"
    store = SharedTaskStore(root / "tasks.json")
    log.expect(tmp_path, root.parent, root)
    with store.db.transaction(write=False) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert conn.execute("PRAGMA synchronous").fetchone() == (2,)  # FULL


def test_durable_publication_and_failed_replace(tmp_path, monkeypatch):
    from mewcode.path_security import secure_atomic_write_text

    path = tmp_path / "result"
    log = _SyncLog(monkeypatch)
    secure_atomic_write_text(path, "initial", root=tmp_path, durable=True)
    log.expect("file", tmp_path)

    def fail(*args, **kwargs):
        raise PermissionError("replace failed")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(PermissionError, match="replace failed"):
        secure_atomic_write_text(path, "discarded", root=tmp_path, durable=True)
    log.expect("file")
    assert path.read_text() == "initial"
    assert not list(tmp_path.glob("*.tmp"))


def test_durable_move_and_unlink_order(tmp_path, monkeypatch):
    from mewcode.path_security import secure_move, secure_unlink

    original = tmp_path / "original"
    original.write_text("payload")
    target = tmp_path / "next" / "item"
    target.parent.mkdir()
    log = _SyncLog(monkeypatch)
    secure_move(original, target, root=tmp_path, durable=True)
    log.expect(target.parent, tmp_path)
    log.fail_at = tmp_path.stat().st_ino
    with pytest.raises(OSError, match="directory sync failure"):
        secure_move(target, original, root=tmp_path, durable=True, exclusive=True)
    assert target.read_text() == original.read_text() == "payload"
    log.expect(tmp_path)
    log.fail_at = None
    secure_unlink(original, root=tmp_path, durable=True)
    log.expect(tmp_path)
    secure_move(target, original, root=tmp_path, durable=True, exclusive=True)
    log.expect(tmp_path, target.parent)


@pytest.mark.parametrize("stage", ["claim", "return", "receipt", "delete"])
def test_transaction_failure_keeps_delivery_recoverable(tmp_path, stage):
    import sqlite3

    box = Mailbox(tmp_path / "mailbox")
    message = _message()
    box.write("worker", message)
    if stage != "claim":
        batch = box.consume("worker")
    event = "UPDATE" if stage in {"claim", "return"} else "DELETE"
    timing = "AFTER" if stage == "delete" else "BEFORE"
    with box.db.transaction() as conn:
        conn.execute(
            f"CREATE TRIGGER fail {timing} {event} ON messages "
            "BEGIN SELECT RAISE(ABORT, 'injected'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="injected"):
        if stage == "claim":
            box.consume("worker")
        elif stage == "return":
            batch.retry()
        else:
            batch.acknowledge()
    with box.db.transaction() as conn:
        conn.execute("DROP TRIGGER fail")
    reopened = Mailbox(tmp_path / "mailbox")
    assert [m.id for m in reopened.read("worker")] == [message.id]
    assert not reopened.write("worker", message)
    reopened.consume("worker").acknowledge()
    assert not reopened.read("worker")
    assert reopened.delivered("worker", message.id)


def _exit_during_transaction(root, stage):
    from mewcode.teams.shared_task import UpdateOperation

    store = SharedTaskStore(root / "tasks.json")
    mailbox = Mailbox(root / "mailbox")
    if stage == "receipt":
        batch = mailbox.consume("worker")
    with store.db.transaction():
        if stage == "task":
            op = UpdateOperation("op", store.current_board_id(), "digest")
            store.apply_update("1", description="changed", operation=op)
        elif stage == "send":
            mailbox.write("worker", _message())
        else:
            batch.acknowledge()
        os._exit(17)


@pytest.mark.parametrize("stage", ["task", "send", "receipt"])
def test_process_exit_before_sqlite_commit(tmp_path, stage):
    import multiprocessing

    store = SharedTaskStore(tmp_path / "tasks.json")
    store.create(title="original")
    mailbox = Mailbox(tmp_path / "mailbox")
    if stage == "receipt":
        mailbox.write("worker", _message())
    process = multiprocessing.get_context("spawn").Process(
        target=_exit_during_transaction, args=(tmp_path, stage),
    )
    process.start()
    try:
        process.join(timeout=20)
        assert process.exitcode == 17
    finally:
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
    assert store.get("1").version == 1
    assert len(mailbox.read("worker")) == int(stage == "receipt")
    assert mailbox.write("worker", _message()) is (stage != "receipt")


def test_directory_sync_is_opt_in_for_other_managed_state(tmp_path, monkeypatch):
    from mewcode.path_security import secure_atomic_write_text, secure_move, secure_unlink

    log = _SyncLog(monkeypatch)
    path = tmp_path / "context" / "result"
    secure_atomic_write_text(path, "content", root=tmp_path)
    secure_move(path, tmp_path / "saved", root=tmp_path)
    secure_unlink(tmp_path / "saved", root=tmp_path)
    log.expect("file")


def test_failed_file_sync_never_publishes_message(tmp_path, monkeypatch):
    from mewcode.path_security import secure_atomic_write_text

    inbox = tmp_path
    original = os.fsync

    def fail_before_publication(fd):
        if stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("file sync failed")
        original(fd)

    monkeypatch.setattr(os, "fsync", fail_before_publication)
    with pytest.raises(OSError, match="file sync failed"):
        secure_atomic_write_text(inbox / "test.json", "data", root=inbox, durable=True)
    assert not list(inbox.glob("*.json"))
    assert not list(inbox.glob("*.tmp"))
