from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from mewcode.teams.database import DATABASE_NAME, TeamDatabase

# The actor name the lead's task tools use; the lead manages the whole board.
LEAD_ACTOR = "lead"
VALID_STATUSES = ("pending", "in_progress", "completed", "blocked", "failed", "cancelled")
# Statuses a teammate still owes work on; a failed teammate's tasks in these
# states are marked failed.
UNFINISHED_STATUSES = frozenset({"pending", "in_progress", "blocked"})
# A prerequisite in one of these states will never complete on its own; the
# tasks waiting on it need the plan changed.
DEAD_END_STATUSES = frozenset({"failed", "cancelled"})


class TaskConflict(Exception):
    """A claim or self-assignment was refused because of the task's state."""


@dataclass
class SharedTask:
    id: str
    title: str
    description: str = ""
    status: str = "pending"  # one of VALID_STATUSES
    assignee: str = ""
    blocks: list[str] = field(default_factory=list)
    blocked_by: list[str] = field(default_factory=list)
    created_by: str = ""
    # Why the task failed; empty unless status == "failed".
    error: str = ""
    # Files or directories the task expects to change. Advisory: overlapping
    # scopes of tasks that can run at the same time are reported, not locked.
    write_scopes: list[str] = field(default_factory=list)
    # Set when someone takes the task over after it failed: who held it and
    # why it failed, so the new owner starts from what went wrong.
    handoff_from: str = ""
    handoff_error: str = ""
    # Set when the task is completed: the completing teammate's turn evidence
    # (a TurnEvidence status, "" when none was recorded) and a one-line summary.
    evidence_status: str = ""
    evidence_summary: str = ""
    # Idempotency key of the TaskCreate operation that made this task; a
    # repeat of that operation returns this task instead of adding another.
    operation_key: str = ""
    version: int = 1

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SharedTask:
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


@dataclass(frozen=True)
class UpdateOperation:
    key: str
    board: str
    digest: str


@dataclass
class UpdateReceipt:
    """Legacy receipts can lack output if interrupted before notification."""
    digest: str
    task_id: str
    version: int
    output: str | None = None


DEFAULT_MAX_REVIEW_FAILURES = 3
PLAN_STATUSES = ("working", "accepted", "needs_user")


@dataclass
class TeamPlan:
    """The team's goal and where it stands in acceptance.

    ``working``: tasks are being done or fixed. ``accepted``: the lead checked
    the result against the acceptance criteria and it passed. ``needs_user``:
    acceptance failed ``max_review_failures`` times; the user decides next.
    The last two refuse new or dispatched work.
    """

    goal: str = ""
    acceptance: str = ""
    status: str = "working"
    max_review_failures: int = DEFAULT_MAX_REVIEW_FAILURES
    review_failures: int = 0
    # Findings of the failed reviews since the goal was last set.
    failed_findings: list[str] = field(default_factory=list)
    accepted_summary: str = ""

    @property
    def is_open(self) -> bool:
        return self.status == "working"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TeamPlan:
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


def _write_task(conn: sqlite3.Connection, task: SharedTask, *, insert: bool = False) -> None:
    details = task.to_dict()
    columns = ("id", "title", "status", "assignee", "version", "operation_key")
    values = [details.pop(name) for name in columns]
    edges = [(task.id, direction, i, other)
             for direction in ("blocks", "blocked_by")
             for i, other in enumerate(details.pop(direction))]
    values.append(json.dumps(details, ensure_ascii=False))
    if insert:
        conn.execute("INSERT INTO tasks VALUES(?, ?, ?, ?, ?, ?, ?)", values)
    else:
        conn.execute(
            "UPDATE tasks SET title=?,status=?,assignee=?,version=?,operation_key=?,details=? WHERE id=?",
            [*values[1:], task.id],
        )
        conn.execute("DELETE FROM task_dependencies WHERE task_id=?", (task.id,))
    conn.executemany("INSERT INTO task_dependencies VALUES(?,?,?,?)", edges)


def _read_tasks(
    conn: sqlite3.Connection, **filters: str,
) -> dict[str, SharedTask]:
    if not filters.keys() <= {"id", "operation_key", "status", "assignee"}:
        raise ValueError("Invalid task filter")
    where = " AND ".join(f"{name}=?" for name in filters) or "1"
    tasks = {
        task_id: SharedTask(
            id=task_id, title=title, status=status, assignee=owner, version=version,
            operation_key=key, **json.loads(details),
        )
        for task_id, title, status, owner, version, key, details in conn.execute(
            "SELECT id,title,status,assignee,version,operation_key,details FROM tasks "
            f"WHERE {where} ORDER BY rowid", tuple(filters.values()),
        )
    }
    if not tasks:
        return tasks
    edges = conn.execute(
        "SELECT task_id, direction, other_id FROM task_dependencies "
        f"WHERE task_id IN (SELECT id FROM tasks WHERE {where}) ORDER BY task_id, direction, position",
        tuple(filters.values()),
    )
    for task_id, direction, other in edges:
        task = tasks[task_id]
        (task.blocks if direction == "blocks" else task.blocked_by).append(other)
    return tasks


@dataclass
class _Board:
    """A consistent, transaction-local view for checks involving multiple tasks."""
    tasks: dict[str, SharedTask]
    plan: TeamPlan
    blockers: dict[str, list[str]] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        for task in self.tasks.values():
            for target in task.blocks:
                self.blockers.setdefault(target, []).append(task.id)

    @classmethod
    def load(cls, conn: sqlite3.Connection) -> _Board:
        return cls(_read_tasks(conn), _read_plan(conn))

    def _all_prerequisites(self, task: SharedTask) -> set[str]:
        seen: set[str] = set()
        pending = list(self._prerequisite_ids(task))
        while pending:
            current = pending.pop()
            if current in seen or current not in self.tasks:
                continue
            seen.add(current)
            pending.extend(self._prerequisite_ids(self.tasks[current]))
        return seen

    def _check_plan_open(self) -> None:
        if not self.plan.is_open:
            raise TaskConflict(self._closed_message())

    def _closed_message(self) -> str:
        if self.plan.status == "accepted":
            return (
                "团队目标已验收通过，任务板不再接受新任务或派发。"
                "如果用户提出了新要求，用 TeamGoal 写明新目标后再继续。"
            )
        return (
            f"验收已失败 {self.plan.review_failures} 次，计划已暂停，任务板不再接受新任务或派发。"
            "请把失败原因和当前进展告诉用户，等用户回复后再用 TeamGoal 重新开始。"
        )

    def _prerequisite_ids(self, task: SharedTask) -> list[str]:
        """Prerequisites from both directions: ``blocked_by`` and others' ``blocks``."""
        ids = list(task.blocked_by)
        for other in self.blockers.get(task.id, ()):
            if other not in ids:
                ids.append(other)
        return ids

    def _unmet(self, task: SharedTask) -> list[SharedTask]:
        return [
            self.tasks[pid]
            for pid in self._prerequisite_ids(task)
            if pid in self.tasks and self.tasks[pid].status != "completed"
        ]

    def _check_ready(self, task: SharedTask) -> None:
        unmet = self._unmet(task)
        if unmet:
            waiting = "、".join(f"[{t.id}] {t.title}（{t.status}）" for t in unmet)
            raise TaskConflict(
                f"任务 {task.id} 还在等前置任务 {waiting} 完成，现在不能开始。"
            )

    def _check_references(self, task_id: str, ids: list[str]) -> None:
        for ref in ids:
            if ref == task_id:
                raise TaskConflict(f"任务 {task_id} 不能依赖自己。")
            if ref not in self.tasks:
                raise TaskConflict(f"依赖的任务 {ref} 不存在，先用 TaskList 确认任务编号。")


def _read_plan(conn: sqlite3.Connection) -> TeamPlan:
    return TeamPlan.from_dict(json.loads(conn.execute("SELECT plan FROM team_plan").fetchone()[0]))


def _save_plan(conn: sqlite3.Connection, plan: TeamPlan) -> None:
    conn.execute("UPDATE team_plan SET plan=?", (json.dumps(plan.to_dict(), ensure_ascii=False),))


class SharedTaskStore:
    def __init__(self, path: str | Path | TeamDatabase) -> None:
        if isinstance(path, TeamDatabase):
            self.db = path
        else:
            source = Path(path)
            if source.name == "tasks.json":
                self.db = TeamDatabase(source.with_name(DATABASE_NAME))
            elif source.suffix == ".sqlite":
                self.db = TeamDatabase(source)
            else:
                # Preserve the full filename, including its extension, for standalone boards.
                self.db = TeamDatabase(source.with_name(source.name + ".sqlite"), legacy_board=source)

    def create(
        self,
        title: str,
        description: str = "",
        assignee: str = "",
        blocks: list[str] | None = None,
        blocked_by: list[str] | None = None,
        created_by: str = "",
        write_scopes: list[str] | None = None,
    ) -> SharedTask:
        with self.db.transaction() as conn:
            return self._insert(
                conn,
                title=title,
                description=description,
                assignee=assignee,
                blocks=blocks,
                blocked_by=blocked_by,
                created_by=created_by,
                write_scopes=write_scopes,
            )

    def _insert(
        self, conn: sqlite3.Connection,
        *,
        title: str,
        description: str = "",
        assignee: str = "",
        blocks: list[str] | None = None,
        blocked_by: list[str] | None = None,
        created_by: str = "",
        write_scopes: list[str] | None = None,
        operation_key: str = "",
    ) -> SharedTask:
        board = _Board(_read_tasks(conn) if blocks or blocked_by else {}, _read_plan(conn))
        board._check_plan_open()
        task_id = str(conn.execute("SELECT next_id FROM team_plan").fetchone()[0])
        board._check_references(task_id, list(blocks or []) + list(blocked_by or []))
        conn.execute("UPDATE team_plan SET next_id=next_id+1")
        task = SharedTask(
            id=task_id,
            title=title,
            description=description,
            assignee=assignee,
            blocks=blocks or [],
            blocked_by=blocked_by or [],
            created_by=created_by,
            write_scopes=normalize_scopes(write_scopes),
            operation_key=operation_key,
        )
        _write_task(conn, task, insert=True)
        return task

    def create_once(
        self, operation_key: str, **fields: Any
    ) -> tuple[SharedTask, bool]:
        """Create a task for *operation_key* unless that operation already did.

        Returns the task and whether it was created now. The check and the
        write share one transaction, with a unique index on nonempty keys.
        """

        if not operation_key:
            raise ValueError("operation_key must not be empty")
        with self.db.transaction() as conn:
            existing = self.find_by_operation(operation_key)
            if existing is not None:
                return existing, False
            return self._insert(conn, **fields, operation_key=operation_key), True

    def find_by_operation(self, operation_key: str) -> SharedTask | None:
        if not operation_key:
            return None
        with self.db.transaction(write=False) as conn:
            return next(iter(_read_tasks(conn, operation_key=operation_key).values()), None)

    def get(self, task_id: str) -> SharedTask | None:
        with self.db.transaction(write=False) as conn:
            return _read_tasks(conn, id=task_id).get(task_id)

    def list_tasks(
        self, status: str | None = None, assignee: str | None = None,
    ) -> list[SharedTask]:
        filters = {k: v for k, v in (("status", status), ("assignee", assignee)) if v}
        with self.db.transaction(write=False) as conn:
            return list(_read_tasks(conn, **filters).values())

    def claim(self, task_id: str, agent_name: str) -> SharedTask | None:
        """Take a task for ``agent_name``; check and write in one transaction.

        Allowed when the task is pending and unassigned or already assigned
        to the caller, or when it failed (a retry, possibly by someone else).
        Claiming a task one already holds is a no-op. Otherwise raise
        ``TaskConflict`` naming the current state and owner.
        """
        with self.db.transaction() as conn:
            board = _Board.load(conn)
            task = board.tasks.get(task_id)
            if task is None:
                return None
            if task.status == "in_progress" and task.assignee == agent_name:
                return task
            board._check_plan_open()
            _check_claimable(task, agent_name)
            board._check_ready(task)
            _record_handoff(task)
            task.status = "in_progress"
            task.assignee = agent_name
            task.error = ""
            task.version += 1
            _write_task(conn, task)
            return task

    def fail_assigned(self, assignees: set[str], error: str) -> list[SharedTask]:
        """Mark every unfinished task owned by one of ``assignees`` failed."""
        with self.db.transaction() as conn:
            board = _Board.load(conn)
            failed = [
                task
                for task in board.tasks.values()
                if task.assignee and task.assignee in assignees and task.status in UNFINISHED_STATUSES
            ]
            for task in failed:
                task.status = "failed"
                task.error = error
                task.version += 1
                _write_task(conn, task)
            return failed

    def update(
        self,
        task_id: str,
        status: str | None = None,
        assignee: str | None = None,
        description: str | None = None,
        add_blocks: list[str] | None = None,
        add_blocked_by: list[str] | None = None,
        *,
        error: str | None = None,
        actor: str = "",
        write_scopes: list[str] | None = None,
        evidence_status: str | None = None,
        evidence_summary: str | None = None,
        expected_version: int | None = None,
    ) -> SharedTask | None:
        """Update without an operation context, preserving the existing store API."""
        result = self.apply_update(
            task_id, status, assignee, description, add_blocks, add_blocked_by,
            error=error, actor=actor, write_scopes=write_scopes,
            evidence_status=evidence_status, evidence_summary=evidence_summary,
            expected_version=expected_version,
        )
        assert not isinstance(result, UpdateReceipt)
        return result[0] if result else None

    def update_receipt(self, operation: UpdateOperation) -> UpdateReceipt | None:
        with self.db.transaction(write=False) as conn:
            if not operation.board or self.current_board_id() != operation.board:
                raise TaskConflict("Task board changed. Read it again with TaskList.")
            row = conn.execute(
                "SELECT digest,task_id,version,output FROM operations "
                "WHERE kind='TaskUpdate' AND key=?", (operation.key,),
            ).fetchone()
            if row and row[0] != operation.digest:
                raise TaskConflict("TaskUpdate key already used with different arguments or actor.")
            return UpdateReceipt(*row) if row else None

    def finish_update(self, operation: UpdateOperation, output: str) -> None:
        with self.db.transaction() as conn:
            if self.update_receipt(operation) is None:
                raise TaskConflict("TaskUpdate receipt is missing.")
            conn.execute(
                "UPDATE operations SET output=? WHERE kind='TaskUpdate' AND key=? AND output IS NULL",
                (output, operation.key),
            )

    def apply_update(
        self,
        task_id: str,
        status: str | None = None,
        assignee: str | None = None,
        description: str | None = None,
        add_blocks: list[str] | None = None,
        add_blocked_by: list[str] | None = None,
        *,
        error: str | None = None,
        actor: str = "",
        write_scopes: list[str] | None = None,
        evidence_status: str | None = None,
        evidence_summary: str | None = None,
        expected_version: int | None = None,
        operation: UpdateOperation | None = None,
    ) -> tuple[SharedTask, str] | UpdateReceipt | None:
        """Return the updated task and former running owner, or a prior receipt.

        Assigning a task to someone else is a reassignment and always allowed.
        Assigning it to ``actor`` (the caller) is a claim and follows the same
        rules as ``claim``, so a teammate cannot take over a task another one
        holds by naming itself.

        Any other change to a task another teammate owns is refused for a
        teammate ``actor``: after a reassignment or takeover, the former owner
        must not be able to complete, fail or rewrite the task. The lead
        (``actor`` ``"lead"``) and internal callers (no ``actor``) manage the
        board and are not limited. The check runs in the same transaction as the
        write, so the owner cannot change in between.
        """
        with self.db.transaction() as conn:
            if operation is not None:
                # Replay must win over a now-stale version or changed owner.
                receipt = self.update_receipt(operation)
                if receipt is not None:
                    return receipt
            board = _Board.load(conn)
            task = board.tasks.get(task_id)
            if task is None:
                return None
            if expected_version is not None and task.version != expected_version:
                raise TaskConflict(
                    f"Task {task_id} version conflict: expected {expected_version}, "
                    f"current {task.version}. Read it again with TaskGet before updating."
                )
            former = task.assignee if task.status == "in_progress" else ""
            if assignee or status in ("pending", "in_progress"):
                board._check_plan_open()
            claiming = bool(actor) and assignee == actor and task.assignee != actor
            if claiming:
                _check_claimable(task, actor)
                board._check_ready(task)
            elif actor and actor != LEAD_ACTOR and task.assignee and task.assignee != actor:
                changes_task = any(
                    value is not None
                    for value in (status, description, error, write_scopes, add_blocks, add_blocked_by)
                )
                if changes_task:
                    raise TaskConflict(
                        f"任务 {task.id} 当前由 {task.assignee} 负责，你不是负责人，不能修改它的状态或内容。"
                        "如果你之前负责过它，说明它已被改派或被别人接手：请停止这个任务的工作，"
                        "不要再提交它的结果；已经改过的文件请在回复里说明。"
                    )
            if status == "in_progress" and task.status != "in_progress":
                board._check_ready(task)
            board._check_references(task.id, list(add_blocks or []) + list(add_blocked_by or []))
            if claiming:
                _record_handoff(task)
            if status is not None:
                task.status = status
                if status == "failed":
                    task.error = error if error is not None else task.error
                else:
                    task.error = ""
                if status == "completed":
                    task.evidence_status = evidence_status or ""
                    task.evidence_summary = evidence_summary or ""
                else:
                    task.evidence_status = ""
                    task.evidence_summary = ""
            elif error is not None and task.status == "failed":
                task.error = error
            if assignee is not None:
                task.assignee = assignee
            if description is not None:
                task.description = description
            if write_scopes is not None:
                task.write_scopes = normalize_scopes(write_scopes)
            if add_blocks:
                for bid in add_blocks:
                    if bid not in task.blocks:
                        task.blocks.append(bid)
            if add_blocked_by:
                for bid in add_blocked_by:
                    if bid not in task.blocked_by:
                        task.blocked_by.append(bid)
            task.version += 1
            if operation is not None:
                conn.execute(
                    "INSERT INTO operations VALUES('TaskUpdate',?,?,?,?,NULL)",
                    (operation.key, operation.digest, task_id, task.version),
                )
            _write_task(conn, task)
            return task, former

    def write_overlaps(self) -> list[tuple[SharedTask, SharedTask, list[str]]]:
        """Pairs of unfinished tasks that may run together and write the same paths.

        Two tasks are ordered, and so never reported, when one is among the
        other's prerequisites, directly or through other tasks.
        """
        with self.db.transaction(write=False) as conn:
            board = _Board.load(conn)
            open_tasks = sorted(
                (t for t in board.tasks.values() if t.status in UNFINISHED_STATUSES and t.write_scopes),
                key=lambda t: _id_key(t.id),
            )
            before = {t.id: board._all_prerequisites(t) for t in open_tasks}
            overlaps = []
            for index, first in enumerate(open_tasks):
                for second in open_tasks[index + 1:]:
                    if first.id in before[second.id] or second.id in before[first.id]:
                        continue
                    shared = _shared_scopes(first.write_scopes, second.write_scopes)
                    if shared:
                        overlaps.append((first, second, shared))
            return overlaps

    def plan(self) -> TeamPlan:
        with self.db.transaction(write=False) as conn:
            return _read_plan(conn)

    def set_goal(
        self,
        goal: str,
        acceptance: str,
        *,
        max_review_failures: int | None = None,
    ) -> TeamPlan:
        """Set or replace the goal; this (re)opens the plan and resets failures."""
        with self.db.transaction() as conn:
            limit = max_review_failures or _read_plan(conn).max_review_failures
            plan = TeamPlan(goal=goal, acceptance=acceptance, max_review_failures=limit)
            _save_plan(conn, plan)
            return plan

    def record_review(self, passed: bool, findings: str) -> TeamPlan:
        """Record the lead's acceptance verdict once every task has ended."""
        with self.db.transaction() as conn:
            board = _Board.load(conn)
            if not board.plan.is_open:
                raise TaskConflict(board._closed_message())
            unfinished = [t for t in board.tasks.values() if t.status in UNFINISHED_STATUSES]
            if unfinished:
                listed = "、".join(f"[{t.id}] {t.title}（{t.status}）" for t in unfinished)
                raise TaskConflict(
                    f"还有未结束的任务：{listed}。等它们完成，或把不再需要的设为 cancelled，再验收。"
                )
            if passed:
                board.plan.status = "accepted"
                board.plan.accepted_summary = findings
            else:
                board.plan.review_failures += 1
                board.plan.failed_findings.append(findings)
                if board.plan.review_failures >= board.plan.max_review_failures:
                    board.plan.status = "needs_user"
            _save_plan(conn, board.plan)
            return board.plan

    def released_by(self, task_id: str) -> list[SharedTask]:
        """Pending tasks that waited on ``task_id`` and can start now."""
        with self.db.transaction(write=False) as conn:
            board = _Board.load(conn)
            return [
                task
                for task in board.tasks.values()
                if task.status == "pending"
                and task_id in board._prerequisite_ids(task)
                and not board._unmet(task)
            ]

    def board(self) -> list[tuple[SharedTask, list[SharedTask]]]:
        """Every task with the prerequisites it still waits for, in one read."""
        with self.db.transaction(write=False) as conn:
            board = _Board.load(conn)
            return [(task, board._unmet(task)) for task in board.tasks.values()]

    def unmet_prerequisites(self, task_id: str) -> list[SharedTask]:
        with self.db.transaction(write=False) as conn:
            board = _Board.load(conn)
            task = board.tasks.get(task_id)
            return board._unmet(task) if task is not None else []

    def init_empty(self) -> None:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM tasks")
            conn.execute("DELETE FROM operations WHERE kind IN ('TaskCreate','TaskUpdate')")
            conn.execute("UPDATE team_plan SET board_id=?,next_id=1,plan='{}'", (uuid.uuid4().hex,))

    def ensure_board_id(self) -> str:
        return self.current_board_id()

    def current_board_id(self) -> str:
        return self.db.board_id()


def normalize_scopes(scopes: list[str] | None) -> list[str]:
    """Project-relative POSIX paths; a trailing slash marks a directory."""
    result: list[str] = []
    for raw in scopes or []:
        text = str(raw).strip().replace("\\", "/")
        if not text:
            continue
        is_dir = text.endswith("/")
        path = PurePosixPath(text)
        normalized = "/".join(part for part in path.parts if part not in (".", ""))
        if not normalized:
            continue
        normalized += "/" if is_dir else ""
        if normalized not in result:
            result.append(normalized)
    return result


def _scope_parts(scope: str) -> tuple[str, ...]:
    return tuple(part for part in scope.rstrip("/").split("/") if part)


def _shared_scopes(left: list[str], right: list[str]) -> list[str]:
    """Paths both lists may write: equal paths, or a path inside the other's directory."""
    shared: list[str] = []
    for a in left:
        for b in right:
            pa, pb = _scope_parts(a), _scope_parts(b)
            if pa[: len(pb)] == pb or pb[: len(pa)] == pa:
                deeper = a if len(pa) >= len(pb) else b
                if deeper not in shared:
                    shared.append(deeper)
    return shared


def _id_key(task_id: str) -> tuple[int, str]:
    return (int(task_id), "") if task_id.isdigit() else (1 << 30, task_id)


def describe_overlaps(overlaps: list[tuple[SharedTask, SharedTask, list[str]]]) -> list[str]:
    return [
        f"[{a.id}] {a.title} 与 [{b.id}] {b.title} 都要改 {'、'.join(shared)}"
        for a, b, shared in overlaps
    ]


def _record_handoff(task: SharedTask) -> None:
    """On a claim, keep who held a failed task and why; clear it otherwise."""
    if task.status == "failed":
        task.handoff_from = task.assignee
        task.handoff_error = task.error
    else:
        task.handoff_from = ""
        task.handoff_error = ""


def _check_claimable(task: SharedTask, agent_name: str) -> None:
    if task.status == "failed":
        return
    if task.status == "pending" and task.assignee in ("", agent_name):
        return
    owner = f"，负责人 {task.assignee}" if task.assignee else ""
    raise TaskConflict(
        f"任务 {task.id} 当前是 {task.status}{owner}，不能认领。"
        "只能认领 pending 且没有负责人（或负责人是你）的任务，或者 failed 的任务。"
    )


def evidence_label(task: SharedTask) -> str:
    """How a completed task's evidence reads on the board; "" when not completed."""
    if task.status != "completed":
        return ""
    if task.evidence_summary:
        return task.evidence_summary
    return "未记录证据"


def lacks_evidence(task: SharedTask) -> bool:
    """A completed task whose change was not shown to pass a check."""
    from mewcode.runtime.turn_evidence import UNSETTLED_STATUSES

    return task.status == "completed" and (
        task.evidence_status in UNSETTLED_STATUSES or not task.evidence_status
    )
