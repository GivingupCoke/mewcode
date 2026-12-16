"""Team operations have one commit point, independent of the session journal."""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import sqlite3
from pathlib import Path

import pytest

from mewcode.runtime.tool_journal import OperationContext, current_operation
from mewcode.teams.mailbox import Mailbox, create_message, operation_message_id
from mewcode.teams.manager import TeamManager
from mewcode.teams.models import AgentTeam, TeammateInfo, TeammateState
from mewcode.teams.shared_task import SharedTaskStore, UpdateOperation
from mewcode.tools.send_message import SendMessageParams, SendMessageTool
from mewcode.tools.task_create import TaskCreateParams, TaskCreateTool
from mewcode.tools.task_update import TaskUpdateParams, TaskUpdateTool


def _team(root):
    manager = TeamManager()
    members = [
        TeammateInfo(
            name=name,
            agent_id=name,
            agent_type="worker",
            model="",
            worktree_path="",
            backend_type="in-process",
            state=TeammateState.RUNNING,
        )
        for name in ("one", "two")
    ]
    manager._teams["alpha"] = AgentTeam(name="alpha", lead_agent_id="lead", members=members)
    store = manager._task_stores["alpha"] = SharedTaskStore(root / "tasks.json")
    box = manager._mailboxes["alpha"] = Mailbox(root / "mailbox")
    return manager, store, box


def _run(tool, params, key="op"):
    refs = []
    token = current_operation.set(OperationContext(key, key, refs.append))
    try:
        return asyncio.run(tool.execute(params)), refs[0]
    finally:
        current_operation.reset(token)


def test_migrate_once_even_if_mailbox_opens_first(tmp_path):
    path = tmp_path / "tasks.json"
    path.write_text(
        json.dumps(
            {
                "board_id": "old",
                "next_id": 8,
                "plan": {"goal": "ship"},
                "tasks": [
                    {"id": "1", "title": "a", "operation_key": "first", "version": 3},
                    {"id": "2", "title": "b", "blocked_by": ["1"]},
                ],
                "updates": {"u": {"digest": "d", "task_id": "1", "version": 3, "output": "ok"}},
            }
        )
    )
    inbox = tmp_path / "mailbox" / "one"
    claimed = inbox / ".processing" / ("a" * 32)
    claimed.mkdir(parents=True)
    (inbox / ".delivered").mkdir()
    for key in ("waiting", "held", "acked"):
        mid = operation_message_id(key, "send")
        msg = create_message("lead", "one", key, message_id=mid, operation_key=key)
        filename = f"{msg.timestamp:.6f}_{mid}.json"
        if key != "waiting":
            (claimed / ("b" * 32 + "_" + filename)).write_text(json.dumps(msg.to_dict()))
        if key != "held":
            (inbox / filename).write_text(json.dumps(msg.to_dict()))
        if key == "acked":
            (inbox / ".delivered" / mid).touch()
    originals = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    box = Mailbox(tmp_path / "mailbox")
    assert (tmp_path / "team.sqlite").is_file()
    store = SharedTaskStore(path)
    assert store.plan().goal == "ship" and store.current_board_id() == "old"
    assert store.find_by_operation("first").version == 3
    assert store.update_receipt(UpdateOperation("u", "old", "d")).output == "ok"
    assert [t.id for t in store.unmet_prerequisites("2")] == ["1"]
    assert store.create("new").id == "8"
    batch = box.consume("one")
    assert sorted(m.content for m in batch) == ["held", "waiting"]
    batch.acknowledge()
    assert not Mailbox(tmp_path / "mailbox").read("one")
    assert box.delivered("one", operation_message_id("acked", "send"))
    assert SharedTaskStore(path).get("8").title == "new"
    assert all(p.read_bytes() == data for p, data in originals.items())


def test_bad_import_can_be_fixed_without_partial_data(tmp_path):
    path = tmp_path / "tasks.json"
    path.write_text('{"tasks":[{"id":"1","title":"one"}]}')
    item = tmp_path / "mailbox" / "one" / "1.000000_broken.json"
    item.parent.mkdir(parents=True)
    item.write_text("{")
    with pytest.raises(ValueError):
        SharedTaskStore(path)
    item.write_text(json.dumps(create_message("lead", "one", "fixed").to_dict()))
    assert SharedTaskStore(path).create("second").id == "2"
    assert len(Mailbox(tmp_path / "mailbox").read("one")) == 1


@pytest.mark.parametrize("action", ["create", "update", "broadcast"])
def test_exception_after_enqueue_rolls_back_everything(tmp_path, monkeypatch, action):
    manager, store, box = _team(tmp_path)
    store.create("first")
    wakeups = []
    monkeypatch.setattr(manager, "wake_member", wakeups.append)
    write = box.write

    def interrupt(*args, **kwargs):
        write(*args, **kwargs)
        raise OSError("injected after enqueue")

    monkeypatch.setattr(box, "write", interrupt)
    if action == "create":
        tool = TaskCreateTool(manager, "alpha", "lead")
        params = TaskCreateParams(title="second", assignee="one")
    elif action == "update":
        tool = TaskUpdateTool(manager, "alpha", "lead")
        params = TaskUpdateParams(task_id="1", expected_version=1, assignee="one")
    else:
        tool = SendMessageTool(manager, "alpha", "lead")
        params = SendMessageParams(to="*", message="hello", summary="s")
    result, ref = _run(tool, params)
    assert result.is_error and not wakeups
    assert not box.read("one") and not box.read("two")
    assert len(store.list_tasks()) == 1 and store.get("1").version == 1
    recovered = asyncio.run(tool.recover_operation("op", ref))
    assert recovered and recovered.is_error
    monkeypatch.setattr(box, "write", write)
    assert not _run(tool, params)[0].is_error
    assert len(box.read("one")) == 1


def _crash(root, committed):
    manager, _, box = _team(root)
    write = box.write

    def interrupt(*args, **kwargs):
        write(*args, **kwargs)
        os._exit(61)

    if committed:
        manager.wake_member = lambda _: os._exit(62)
    else:
        box.write = interrupt
    _run(TaskUpdateTool(manager, "alpha", "lead"), TaskUpdateParams(task_id="1", expected_version=1, assignee="one"))


@pytest.mark.parametrize("committed", [False, True])
def test_hard_exit_before_commit_or_at_wakeup(tmp_path, committed):
    _, store, box = _team(tmp_path)
    store.create("first")
    proc = multiprocessing.get_context("spawn").Process(target=_crash, args=(tmp_path, committed))
    proc.start()
    try:
        proc.join(20)
        assert proc.exitcode == (62 if committed else 61)
    finally:
        if proc.is_alive():
            proc.terminate()
            proc.join(5)
    assert store.get("1").version == 1 + committed
    assert len(box.read("one")) == int(committed)
    with sqlite3.connect(tmp_path / "team.sqlite") as conn:
        rows = conn.execute("SELECT output FROM operations").fetchall()
    assert len(rows) == int(committed)
    if committed:
        assert "version 2" in rows[0][0]


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_refuses_linked_database_files(tmp_path, suffix):
    outside = tmp_path / "outside"
    outside.write_bytes(b"unchanged")
    (tmp_path / ("team.sqlite" + suffix)).symlink_to(outside)
    with pytest.raises(OSError):
        SharedTaskStore(tmp_path / "tasks.json")
    assert outside.read_bytes() == b"unchanged"


def test_first_open_is_serialized_and_imports_only_once(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    old = tmp_path / "tasks.json"
    old.write_text('{"board_id":"original","tasks":[{"id":"1","title":"old"}]}')
    start = Barrier(6)

    def open_team(index):
        start.wait(timeout=10)
        if index % 2:
            return Mailbox(tmp_path / "mailbox").db.board_id()
        return SharedTaskStore(old).current_board_id()

    with ThreadPoolExecutor(max_workers=6) as workers:
        assert set(workers.map(open_team, range(6))) == {"original"}
    assert len(SharedTaskStore(old).list_tasks()) == 1


def test_missing_database_does_not_silently_reimport_stale_backup(tmp_path):
    old = tmp_path / "tasks.json"
    old.write_text('{"tasks":[{"id":"1","title":"old"}]}')
    store = SharedTaskStore(old)
    store.create("new")
    store.db.path.rename(tmp_path / "saved.sqlite")
    with pytest.raises(OSError, match="restore"):
        Mailbox(tmp_path / "mailbox")
    assert not store.db.path.exists()


def test_new_team_uses_one_database_across_managers(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    lead = TeamManager()
    child = TeamManager()
    try:
        team = lead.create_team("alpha", "lead", teammate_mode="in-process")
        root = Path(team.config_path).parent
        assert (root / "team.sqlite").is_file()
        assert not (root / "tasks.json").exists() and not (root / "mailbox").exists()
        child.get_team("alpha", recover_orphans=False)
        task = lead.get_task_store("alpha").create("work")
        assert child.get_task_store("alpha").claim(task.id, "one").version == 2
        child.get_mailbox("alpha").write("lead", create_message("one", "lead", "claimed"))
        assert lead.get_mailbox("alpha").read("lead")[0].content == "claimed"
        assert lead.get_task_store("alpha").get(task.id).assignee == "one"
    finally:
        lead.close()
        child.close()


@pytest.mark.parametrize("action", ["create", "broadcast"])
def test_replay_uses_original_result_not_current_team_state(tmp_path, action):
    manager, store, box = _team(tmp_path)
    if action == "create":
        tool = TaskCreateTool(manager, "alpha", "lead")
        params = TaskCreateParams(title="first", assignee="one")
        changed = TaskCreateParams(title="different")
    else:
        tool = SendMessageTool(manager, "alpha", "lead")
        params = SendMessageParams(to="*", message="hello", summary="hi")
        changed = SendMessageParams(to="*", message="different", summary="hi")
    first, ref = _run(tool, params)
    assert not first.is_error
    box.consume("one").acknowledge()
    if action == "create":
        store.update("1", assignee="two")
    else:
        manager.get_team("alpha").members[1].set_state(TeammateState.STOPPED)
    replay, _ = _run(tool, params)
    assert first.output in replay.output
    assert _run(tool, changed)[0].is_error
    recovered = asyncio.run(tool.recover_operation("op", ref))
    assert recovered.content == first.output
    assert not box.read("one") and len(box.read("two")) == int(action == "broadcast")


@pytest.mark.parametrize("action", ["create", "update"])
def test_lead_recovery_keeps_the_complete_tool_output(tmp_path, action):
    from mewcode.tools.lead_team_tools import LeadTaskCreateTool, LeadTaskUpdateTool

    manager, store, _ = _team(tmp_path)
    if action == "create":
        tool = LeadTaskCreateTool(manager)
        params = tool.params_model(title="task", assignee="one")
    else:
        store.create("task")
        tool = LeadTaskUpdateTool(manager)
        params = tool.params_model(task_id="1", expected_version=1, assignee="one")
    first, ref = _run(tool, params)
    recovered = asyncio.run(tool.recover_operation("op", ref))
    assert not first.is_error and "TaskList" in first.output
    assert recovered.content == first.output


def test_retry_does_not_depend_on_recipient_still_being_online(tmp_path):
    manager, _, box = _team(tmp_path)
    tool = SendMessageTool(manager, "alpha", "lead")
    params = SendMessageParams(to="one", message="hello", summary="hi")
    first, _ = _run(tool, params)
    manager.get_team("alpha").members[0].set_state(TeammateState.STOPPED)
    repeated, _ = _run(tool, params)
    assert first.output in repeated.output and not repeated.is_error
    assert len(box.read("one")) == 1


def _interrupt_import(root):
    from mewcode.teams import legacy

    def interrupt(conn, path):
        assert conn.execute("SELECT id FROM tasks").fetchall() == [("1",)]
        os._exit(63)

    legacy._import_mailbox = interrupt
    SharedTaskStore(root / "tasks.json")


def test_process_exit_halfway_through_migration_retries_import(tmp_path):
    path = tmp_path / "tasks.json"
    path.write_text('{"tasks":[{"id":"1","title":"old"}]}')
    inbox = tmp_path / "mailbox" / "one"
    inbox.mkdir(parents=True)
    (inbox / "1.000000_m.json").write_text(json.dumps(create_message("lead", "one", "work").to_dict()))
    proc = multiprocessing.get_context("spawn").Process(target=_interrupt_import, args=(tmp_path,))
    proc.start()
    try:
        proc.join(20)
        assert proc.exitcode == 63
    finally:
        if proc.is_alive():
            proc.terminate()
            proc.join(5)
    assert not (tmp_path / ".legacy-imported").exists()
    assert [task.id for task in SharedTaskStore(path).list_tasks()] == ["1"]
    assert [m.content for m in Mailbox(tmp_path / "mailbox").read("one")] == ["work"]


@pytest.mark.parametrize("opened", [False, True])
def test_old_team_reader_cannot_write_after_same_name_recreated(tmp_path, monkeypatch, opened):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    lead, old = TeamManager(), TeamManager()
    try:
        lead.create_team("alpha", "lead", teammate_mode="in-process")
        lead.get_task_store("alpha").create("old")
        old.get_team("alpha", recover_orphans=False)
        if opened:
            old.get_task_store("alpha").get("1")
        asyncio.run(lead.delete_team("alpha"))
        lead.create_team("alpha", "lead", teammate_mode="in-process")
        new = lead.get_task_store("alpha")
        new.create("replacement")
        tool = TaskUpdateTool(old, "alpha", "worker")
        result = asyncio.run(tool.execute(TaskUpdateParams(
            task_id="1", status="completed", expected_version=1,
        )))
        assert result.is_error and new.get("1").version == 1
        with pytest.raises(OSError, match="replaced"):
            old.get_mailbox("alpha").write("lead", create_message("worker", "lead", "old"))
        with new.db.transaction():
            with pytest.raises(OSError, match="replaced"):
                old.get_task_store("alpha").claim("1", "worker")
        assert not lead.get_mailbox("alpha").read("lead")
        assert new.get("1").status == "pending"
    finally:
        old.close()
        lead.close()


def test_custom_task_paths_do_not_share_imports_or_markers(tmp_path):
    a = tmp_path / "a.json"
    b = tmp_path / "b.json"
    a.write_text('{"tasks":[{"id":"3","title":"from A"}]}')
    b.write_text('{"tasks":[{"id":"4","title":"from B"}]}')
    (tmp_path / "tasks.json").write_text('{"tasks":[{"id":"1","title":"team"}]}')
    (tmp_path / "mailbox" / "one").mkdir(parents=True)
    (tmp_path / "mailbox" / "one" / "item.json").write_text(
        json.dumps(create_message("lead", "one", "team only").to_dict()))
    first, second = SharedTaskStore(a), SharedTaskStore(b)
    assert [t.title for t in first.list_tasks()] == ["from A"]
    assert [t.title for t in second.list_tasks()] == ["from B"]
    assert not Mailbox(first.db).read("one")
    assert first.create("more").id == "4"
    assert SharedTaskStore(a).get("4").title == "more"
    assert second.get("4").title == "from B"
    assert [t.title for t in SharedTaskStore(tmp_path / "tasks.json").list_tasks()] == ["team"]
    assert [m.content for m in Mailbox(tmp_path / "mailbox").read("one")] == ["team only"]
    first.db.path.rename(tmp_path / "saved")
    with pytest.raises(OSError, match="restore"):
        SharedTaskStore(a)
    assert SharedTaskStore(b).get("4").title == "from B"


def test_migrated_create_cannot_notify_later_assignee(tmp_path, monkeypatch):
    (tmp_path / "tasks.json").write_text(json.dumps({"tasks": [
        {"id": "1", "title": "original", "operation_key": "old", "assignee": "two", "version": 2}
    ]}))
    manager, store, box = _team(tmp_path)
    wakeups = []
    monkeypatch.setattr(manager, "wake_member", wakeups.append)
    tool = TaskCreateTool(manager, "alpha", "lead")
    result, ref = _run(tool, TaskCreateParams(title="original", assignee="one"), "old")
    assert not result.is_error and "already created" in result.output
    assert not wakeups and not box.read("two") and not box.read("one")
    assert store.get("1").version == 2 and len(store.list_tasks()) == 1
    assert not asyncio.run(tool.recover_operation("old", ref)).is_error


@pytest.mark.parametrize("state", ["inbox", "consumed"])
def test_migrated_send_without_original_targets_never_expands_broadcast(tmp_path, state):
    mid = operation_message_id("old", "send")
    inbox = tmp_path / "mailbox" / "one"
    (inbox / ".delivered").mkdir(parents=True)
    if state == "consumed":
        (inbox / ".delivered" / mid).touch()
    else:
        msg = create_message("lead", "*", "previous", message_id=mid, operation_key="old")
        (inbox / "old.json").write_text(json.dumps(msg.to_dict()))
    manager, _, box = _team(tmp_path)
    tool = SendMessageTool(manager, "alpha", "lead")
    result, ref = _run(tool, SendMessageParams(to="*", message="previous", summary="old"), "old")
    assert not box.read("two") and len(box.read("one")) == int(state == "inbox")
    assert result.is_error and result.outcome == "unknown"
    restored = asyncio.run(tool.recover_operation("old", ref))
    assert restored is None or restored.outcome == "unknown"


def _confirmed_retry(tmp_path, tool, params, original):
    from types import SimpleNamespace
    from mewcode.langgraph_runtime.tools import MewCodeToolExecutionMiddleware
    from mewcode.permissions.unconfirmed import UnconfirmedOperations
    from mewcode.runtime.tool_journal import OperationIntent, ToolJournal, arguments_digest
    from mewcode.tools import ToolRegistry

    journal = ToolJournal(tmp_path / "session.sqlite")
    args = params.model_dump()
    tracker = UnconfirmedOperations(None)
    tracker.record(tool, args, "unknown", "first")
    middleware = MewCodeToolExecutionMiddleware(
        ToolRegistry(), [], permission_checker=SimpleNamespace(unconfirmed_operations=tracker),
        tool_journal_provider=lambda: journal,
    )
    try:
        journal.begin(OperationIntent("first", "call1", tool.name, "runtime", arguments_digest(args)))
        if original is not None:
            journal.set_effect_ref("first", original)
        operation = middleware._begin_operation(
            SimpleNamespace(tool_call={"id": "call2"}), {"arguments": args, "internal_call_id": "retry"},
            tool, params, None,
        )
        token = current_operation.set(operation.context)
        try:
            result = asyncio.run(tool.execute_authorized(params))
            return result, journal.get("retry").effect_ref
        finally:
            current_operation.reset(token)
    finally:
        journal.close()


@pytest.mark.parametrize("recipients", [None, ["one"], ["one", "two"]])
def test_journal_retry_uses_original_broadcast_scope(tmp_path, recipients):
    from dataclasses import replace

    manager, _, box = _team(tmp_path)
    team = manager.get_team("alpha")
    team.members.append(replace(team.members[0], name="three", agent_id="three"))
    mid = operation_message_id("first", "send")
    if recipients is not None:
        box.write("one", create_message("lead", "*", "old", operation_key="first", message_id=mid))
        box.consume("one").acknowledge()
    ref = {"team": "alpha", "recipients": recipients, "message": mid} if recipients else None
    params = SendMessageParams(to="*", message="old", summary="s")
    tool = SendMessageTool(manager, "alpha", "lead")
    result, retry_ref = _confirmed_retry(tmp_path, tool, params, ref)
    assert not box.read("three") and not box.read("one")
    if recipients is None:
        assert result.is_error and result.outcome == "unknown" and not box.read("two")
    else:
        assert not result.is_error and retry_ref["recipients"] == recipients
        assert len(box.read("two")) == int("two" in recipients)
        assert not asyncio.run(tool.recover_operation("first", retry_ref)).is_error


@pytest.mark.parametrize("action", ["send", "create", "update"])
def test_original_journal_cannot_target_replacement_board(tmp_path, action):
    manager, store, box = _team(tmp_path)
    store.create("new")
    ref = {"team": "alpha", "board": "obsolete"}
    if action == "send":
        tool = SendMessageTool(manager, "alpha", "lead")
        params = SendMessageParams(to="one", message="old", summary="s")
        ref.update(recipients=["one"], message=operation_message_id("first", "send"))
    elif action == "create":
        tool = TaskCreateTool(manager, "alpha", "lead")
        params = TaskCreateParams(title="old")
    else:
        tool = TaskUpdateTool(manager, "alpha", "lead")
        params = TaskUpdateParams(task_id="1", expected_version=1, status="completed")
    result, _ = _confirmed_retry(tmp_path, tool, params, ref)
    assert result.is_error and result.outcome == "unknown"
    assert not box.read("one") and len(store.list_tasks()) == 1 and store.get("1").version == 1


def test_old_teammate_tools_cannot_follow_manager_to_new_team(tmp_path, monkeypatch):
    from mewcode.tools.task_claim import TaskClaimParams, TaskClaimTool
    from mewcode.tools.task_get import TaskGetParams, TaskGetTool
    from mewcode.tools.task_list import TaskListParams, TaskListTool

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    manager = TeamManager()
    try:
        manager.create_team("alpha", "lead", teammate_mode="in-process")
        manager.get_task_store("alpha").create("old")
        calls = [
            (TaskGetTool(manager, "alpha"), TaskGetParams(task_id="1")),
            (TaskListTool(manager, "alpha"), TaskListParams()),
            (TaskClaimTool(manager, "alpha", "worker"), TaskClaimParams(task_id="1")),
            (TaskUpdateTool(manager, "alpha", "worker"), TaskUpdateParams(task_id="1", expected_version=1, description="old")),
            (TaskCreateTool(manager, "alpha", "worker"), TaskCreateParams(title="old")),
            (SendMessageTool(manager, "alpha", "worker"), SendMessageParams(to="lead", message="old", summary="s")),
        ]
        asyncio.run(manager.delete_team("alpha"))
        manager.create_team("alpha", "lead", teammate_mode="in-process")
        new = manager.get_task_store("alpha")
        new.create("replacement")
        results = [asyncio.run(tool.execute(params)) for tool, params in calls]
        assert all(result.is_error and "replaced" in result.output for result in results)
        assert not manager.get_mailbox("alpha").read("lead")
        assert [task.version for task in new.list_tasks()] == [1]
    finally:
        manager.close()


def test_v1_upgrade_keeps_board_receipts_and_mailbox(tmp_path):
    from mewcode.teams.database import _SCHEMA

    path = tmp_path / "team.sqlite"
    with sqlite3.connect(path) as conn:
        conn.executescript(_SCHEMA)
        conn.execute("INSERT INTO team_plan VALUES (1,'original',2,'{}')")
        conn.execute("INSERT INTO tasks VALUES ('1','task','pending','',1,'op','{}')")
        conn.execute("INSERT INTO operations VALUES ('TaskCreate','op','d','1',1,'created')")
        conn.execute("INSERT INTO recipients VALUES ('one')")
        conn.execute("INSERT INTO deliveries VALUES ('one','existing')")
        conn.execute("PRAGMA user_version=1")
    conn.close()
    store = SharedTaskStore(path)
    box = Mailbox(tmp_path / "mailbox")
    assert store.current_board_id() == "original"
    assert store.get("1").title == "task"
    assert store.db.result("TaskCreate", "op", "d") == "created"
    assert box.delivery_recipients("existing") == {"one"}
    with store.db.transaction() as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (2,)
        assert box.db.board_id() == "original"
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)


@pytest.mark.parametrize("action", ["create", "update"])
def test_retry_checks_original_actor_even_before_first_commit(tmp_path, action):
    from mewcode.runtime.tool_journal import arguments_digest

    manager, store, _ = _team(tmp_path)
    store.create("new")
    ref = {"team": "alpha", "board": store.current_board_id()}
    if action == "create":
        tool = TaskCreateTool(manager, "alpha", "two")
        params = TaskCreateParams(title="old")
        ref["digest"] = arguments_digest(["alpha", {**params.model_dump(), "created_by": "one"}])
    else:
        tool = TaskUpdateTool(manager, "alpha", "two")
        params = TaskUpdateParams(task_id="1", expected_version=1, description="old")
        ref["digest"] = arguments_digest(["one", "alpha", params.model_dump()])
    result, _ = _confirmed_retry(tmp_path, tool, params, ref)
    assert result.is_error and result.outcome == "unknown"
    assert [task.version for task in store.list_tasks()] == [1]
