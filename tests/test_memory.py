from __future__ import annotations

import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from runtime_support import ScriptedChatModel

from mewcode.conversation import (
    ConversationManager,
    Message,
    ToolResultBlock,
    ToolUseBlock,
)
from mewcode.memory.auto_memory import MemoryManager
from mewcode.memory.instructions import (
    MAX_INCLUDE_DEPTH,
    load_instructions,
    process_includes,
)
from mewcode.memory.session import (
    RecordType,
    Session,
    SessionManager,
    SessionMeta,
    SessionRecord,
    build_time_gap_message,
    make_compact_boundary,
    parse_compact_boundary,
    records_to_messages,
    validate_message_chain,
)

# =========================================================================
# A. 指令文件（MEWCODE.md）
# =========================================================================

class TestProcessIncludes:
    def test_no_includes(self, tmp_path: Path) -> None:
        content = "line1\nline2\nline3"
        result = process_includes(content, tmp_path, tmp_path)
        assert result == content

    def test_basic_include(self, tmp_path: Path) -> None:
        child = tmp_path / "child.md"
        child.write_text("included content", encoding="utf-8")
        content = "before\n@include ./child.md\nafter"
        result = process_includes(content, tmp_path, tmp_path)
        assert "included content" in result
        assert "before" in result
        assert "after" in result

    def test_recursive_include(self, tmp_path: Path) -> None:
        grandchild = tmp_path / "grandchild.md"
        grandchild.write_text("deep content", encoding="utf-8")
        child = tmp_path / "child.md"
        child.write_text("@include ./grandchild.md", encoding="utf-8")
        content = "@include ./child.md"
        result = process_includes(content, tmp_path, tmp_path)
        assert "deep content" in result

    def test_depth_limit(self, tmp_path: Path) -> None:
        content = "should stop"
        result = process_includes(content, tmp_path, tmp_path, depth=MAX_INCLUDE_DEPTH)
        assert result == content

    def test_path_outside_project_blocked(self, tmp_path: Path) -> None:
        content = "@include ../../etc/passwd"
        result = process_includes(content, tmp_path, tmp_path)
        assert "blocked: path outside project" in result

    def test_file_not_found(self, tmp_path: Path) -> None:
        content = "@include ./nonexistent.md"
        result = process_includes(content, tmp_path, tmp_path)
        assert "skipped: file not found" in result

class TestLoadInstructions:
    def test_single_layer(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        mewcode_md = tmp_path / "MEWCODE.md"
        mewcode_md.write_text("project instructions", encoding="utf-8")
        result = load_instructions(str(tmp_path))
        assert "project instructions" in result

    def test_multi_layer_priority(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root_md = tmp_path / "MEWCODE.md"
        root_md.write_text("root level", encoding="utf-8")
        dotdir = tmp_path / ".mewcode"
        dotdir.mkdir()
        dot_md = dotdir / "MEWCODE.md"
        dot_md.write_text("dotdir level", encoding="utf-8")
        result = load_instructions(str(tmp_path))
        assert result.index("root level") < result.index("dotdir level")
        assert "\n---\n" in result

    def test_no_files_returns_empty(self, tmp_path: Path) -> None:
        result = load_instructions(str(tmp_path))
        assert result == ""

    def test_missing_worktree_local_instructions_fall_back_to_source(
        self, tmp_path: Path
    ) -> None:
        workspace = tmp_path / "worktree"
        source = tmp_path / "source"
        workspace.mkdir()
        local_dir = source / ".mewcode"
        local_dir.mkdir(parents=True)
        (local_dir / "MEWCODE.md").write_text(
            "source-only instructions", encoding="utf-8"
        )

        result = load_instructions(str(workspace), fallback_root=str(source))

        assert "source-only instructions" in result

# =========================================================================
# B. 会话记录 SessionRecord
# =========================================================================

class TestSessionRecord:
    def test_user_message_roundtrip(self) -> None:
        msg = Message(role="user", content="hello world")
        records = SessionRecord.from_message(msg)
        assert len(records) == 1
        assert records[0].type == RecordType.USER
        assert records[0].content == "hello world"

        line = records[0].to_jsonl()
        restored = SessionRecord.from_jsonl(line)
        assert restored is not None
        assert restored.type == RecordType.USER
        assert restored.content == "hello world"

    def test_assistant_with_tool_uses(self) -> None:
        msg = Message(
            role="assistant",
            content="Let me check",
            tool_uses=[
                ToolUseBlock(tool_use_id="t1", tool_name="ReadFile", arguments={"path": "/a"})
            ],
        )
        records = SessionRecord.from_message(msg)
        assert len(records) == 1
        assert records[0].type == RecordType.ASSISTANT
        assert isinstance(records[0].content, list)
        assert records[0].content[0]["type"] == "text"
        assert records[0].content[1]["type"] == "tool_use"

    def test_tool_results_multiple_records(self) -> None:
        msg = Message(
            role="user",
            content="",
            tool_results=[
                ToolResultBlock(tool_use_id="t1", content="result1"),
                ToolResultBlock(tool_use_id="t2", content="result2", is_error=True),
            ],
        )
        records = SessionRecord.from_message(msg)
        assert len(records) == 2
        assert records[0].type == RecordType.TOOL_RESULT
        assert records[0].tool_use_id == "t1"
        assert records[1].is_error is True

    def test_malformed_jsonl_returns_none(self) -> None:
        assert SessionRecord.from_jsonl("{bad json") is None
        assert SessionRecord.from_jsonl('{"type":"unknown","content":"x","timestamp":"2025-01-01T00:00:00"}') is None

    def test_plain_assistant_message(self) -> None:
        msg = Message(role="assistant", content="done")
        records = SessionRecord.from_message(msg)
        assert len(records) == 1
        assert records[0].content == "done"

# =========================================================================
# C. 会话 Session 与会话管理器 SessionManager
# =========================================================================

class TestSession:
    def test_update_usage_persists_input_and_output_tokens(
        self, tmp_path: Path
    ) -> None:
        manager = SessionManager(str(tmp_path))
        session = manager.create()

        session.update_usage(input_tokens=120, output_tokens=30)
        session.close()
        resumed = manager.resume(session.session_id)
        assert resumed is not None
        assert resumed.session.meta.input_tokens == 120
        assert resumed.session.meta.output_tokens == 30
        assert resumed.session.meta.total_tokens == 150
        resumed.session.close()

    def test_append_writes_human_readable_jsonl_and_updates_metadata(
        self, tmp_path: Path
    ) -> None:
        sessions_dir = tmp_path / ".mewcode" / "sessions"
        sessions_dir.mkdir(parents=True)
        meta = SessionMeta(id="test_session")
        meta.save(sessions_dir / "test_session.meta")
        jsonl_path = sessions_dir / "test_session.jsonl"

        with open(jsonl_path, "a", encoding="utf-8") as f:
            session = Session("test_session", f, meta, sessions_dir)
            session.append(Message(role="user", content="hello"))
            session.append(Message(role="assistant", content="hi"))

        lines = jsonl_path.read_text(encoding="utf-8").strip().splitlines()
        records = [SessionRecord.from_jsonl(line) for line in lines]
        assert [record.content for record in records if record is not None] == [
            "hello",
            "hi",
        ]
        assert meta.message_count == 2
        assert meta.title == "hello"

    def test_jsonl_write_failure_does_not_block_metadata_update(
        self, tmp_path: Path
    ) -> None:
        sessions_dir = tmp_path / ".mewcode" / "sessions"
        sessions_dir.mkdir(parents=True)
        meta = SessionMeta(id="test_session")
        (sessions_dir / "test_session.jsonl").mkdir()
        session = Session("test_session", None, meta, sessions_dir)

        session.append(Message(role="user", content="hello"))

        assert meta.message_count == 1
        assert SessionMeta.load(sessions_dir / "test_session.meta") is not None

    @pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are not Windows ACLs")
    def test_jsonl_and_metadata_are_private(self, tmp_path: Path) -> None:
        manager = SessionManager(str(tmp_path))
        session = manager.create()
        session.append(Message(role="user", content="secret"))

        jsonl_path = manager._sessions_dir / f"{session.session_id}.jsonl"
        meta_path = manager._sessions_dir / f"{session.session_id}.meta"
        assert stat.S_IMODE(jsonl_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(meta_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(manager._sessions_dir.stat().st_mode) == 0o700

    def test_title_set_from_first_user_message(self, tmp_path: Path) -> None:
        sessions_dir = tmp_path / ".mewcode" / "sessions"
        sessions_dir.mkdir(parents=True)
        meta = SessionMeta(id="test_session")
        jsonl_path = sessions_dir / "test_session.jsonl"

        with open(jsonl_path, "a", encoding="utf-8") as f:
            session = Session("test_session", f, meta, sessions_dir)
            session.append(Message(role="assistant", content="welcome"))
            assert meta.title == ""
            session.append(Message(role="user", content="my first question"))
            assert meta.title == "my first question"

class TestSessionManager:

    def test_create_and_list(self, tmp_path: Path) -> None:
        mgr = SessionManager(str(tmp_path))
        s1 = mgr.create()
        s1.append(Message(role="user", content="test"))
        s1.close()

        s2 = mgr.create()
        s2.append(Message(role="user", content="test2"))
        s2.close()

        metas = mgr.list()
        assert len(metas) == 2
        assert metas[0].last_active >= metas[1].last_active

    def test_delete(self, tmp_path: Path) -> None:
        mgr = SessionManager(str(tmp_path))
        s = mgr.create()
        sid = s.session_id
        s.close()

        assert mgr.delete(sid) is True
        assert mgr.delete(sid) is False
        assert len(mgr.list()) == 0

    def test_cleanup_removes_old_sessions(self, tmp_path: Path) -> None:
        mgr = SessionManager(str(tmp_path))
        s = mgr.create()
        s.meta.last_active = datetime.now(timezone.utc) - timedelta(days=31)
        s.meta.save(mgr._sessions_dir / f"{s.session_id}.meta")
        s.close()

        removed = mgr.cleanup(max_age_days=30)
        assert removed == 1
        assert len(mgr.list()) == 0

    @pytest.mark.asyncio
    async def test_coordinated_cleanup_removes_checkpoint_before_catalog(
        self, tmp_path: Path
    ) -> None:
        from mewcode.memory.session import cleanup_expired_sessions

        manager = SessionManager(str(tmp_path))
        session = manager.create()
        session.meta.last_active = datetime.now(timezone.utc) - timedelta(days=31)
        session.meta.save(manager._sessions_dir / f"{session.session_id}.meta")
        session.close()
        deleted_threads: list[str] = []

        class _Runtime:
            async def delete_session(self, session_id: str) -> bool:
                deleted_threads.append(session_id)
                return True

        removed = await cleanup_expired_sessions(manager, _Runtime(), max_age_days=30)

        assert removed == 1
        assert deleted_threads == [session.session_id]
        assert manager.resume(session.session_id) is None

    def test_resume_rejects_catalog_path_traversal(self, tmp_path: Path) -> None:
        manager = SessionManager(str(tmp_path))
        escaped = manager._sessions_dir.parent / "escaped.meta"
        SessionMeta(id="escaped").save(escaped)

        assert manager.resume("../escaped") is None

    def test_create_generates_valid_id(self, tmp_path: Path) -> None:
        mgr = SessionManager(str(tmp_path))
        s = mgr.create()
        assert s.session_id.startswith("session_")
        assert len(s.session_id.split("_")) == 4
        s.close()

# =========================================================================
# D. 消息链校验与会话恢复
# =========================================================================

class TestValidateMessageChain:
    def test_complete_chain(self) -> None:
        now = datetime.now(timezone.utc)
        records = [
            SessionRecord(type=RecordType.USER, content="hi", timestamp=now),
            SessionRecord(
                type=RecordType.ASSISTANT,
                content=[
                    {"type": "text", "text": "checking"},
                    {"type": "tool_use", "id": "t1", "name": "ReadFile", "input": {}},
                ],
                timestamp=now,
            ),
            SessionRecord(
                type=RecordType.TOOL_RESULT,
                content="file content",
                timestamp=now,
                tool_use_id="t1",
            ),
            SessionRecord(type=RecordType.ASSISTANT, content="done", timestamp=now),
        ]
        assert validate_message_chain(records) == 4

    def test_truncate_at_missing_tool_result(self) -> None:
        now = datetime.now(timezone.utc)
        records = [
            SessionRecord(type=RecordType.USER, content="hi", timestamp=now),
            SessionRecord(type=RecordType.ASSISTANT, content="ok", timestamp=now),
            SessionRecord(
                type=RecordType.ASSISTANT,
                content=[
                    {"type": "tool_use", "id": "t2", "name": "Bash", "input": {}},
                ],
                timestamp=now,
            ),
        ]
        assert validate_message_chain(records) == 2

    def test_empty_records(self) -> None:
        assert validate_message_chain([]) == 0

class TestRecordsToMessages:
    def test_basic_roundtrip(self) -> None:
        now = datetime.now(timezone.utc)
        records = [
            SessionRecord(type=RecordType.USER, content="hello", timestamp=now),
            SessionRecord(type=RecordType.ASSISTANT, content="world", timestamp=now),
        ]
        messages = records_to_messages(records)
        assert len(messages) == 2
        assert messages[0].role == "user"
        assert messages[1].role == "assistant"

    def test_tool_result_grouping(self) -> None:
        now = datetime.now(timezone.utc)
        records = [
            SessionRecord(type=RecordType.USER, content="go", timestamp=now),
            SessionRecord(
                type=RecordType.ASSISTANT,
                content=[
                    {"type": "tool_use", "id": "t1", "name": "ReadFile", "input": {}},
                    {"type": "tool_use", "id": "t2", "name": "Bash", "input": {}},
                ],
                timestamp=now,
            ),
            SessionRecord(
                type=RecordType.TOOL_RESULT, content="r1", timestamp=now, tool_use_id="t1"
            ),
            SessionRecord(
                type=RecordType.TOOL_RESULT, content="r2", timestamp=now, tool_use_id="t2"
            ),
            SessionRecord(type=RecordType.ASSISTANT, content="done", timestamp=now),
        ]
        messages = records_to_messages(records)
        assert len(messages) == 4
        assert messages[0].role == "user"
        assert messages[1].role == "assistant"
        assert len(messages[1].tool_uses) == 2
        assert messages[2].role == "user"
        assert len(messages[2].tool_results) == 2
        assert messages[3].role == "assistant"

    def test_system_prompt_skipped(self) -> None:
        now = datetime.now(timezone.utc)
        records = [
            SessionRecord(type=RecordType.SYSTEM_PROMPT, content="system", timestamp=now),
            SessionRecord(type=RecordType.USER, content="hi", timestamp=now),
        ]
        messages = records_to_messages(records)
        assert len(messages) == 1
        assert messages[0].content == "hi"

class TestSessionResume:
    def test_resume_returns_catalog_entry_without_duplicate_messages(self, tmp_path: Path) -> None:
        mgr = SessionManager(str(tmp_path))
        s = mgr.create()
        sid = s.session_id
        s.append(Message(role="user", content="hello"))
        s.append(Message(role="assistant", content="hi"))
        s.close()

        result = mgr.resume(sid)
        assert result is not None
        assert result.messages == []
        result.session.close()

    def test_resume_nonexistent_returns_none(self, tmp_path: Path) -> None:
        mgr = SessionManager(str(tmp_path))
        assert mgr.resume("nonexistent") is None

    def test_resume_truncates_incomplete_chain(self, tmp_path: Path) -> None:
        mgr = SessionManager(str(tmp_path))
        s = mgr.create()
        sid = s.session_id
        s.append(Message(role="user", content="start"))
        s.append(Message(role="assistant", content="ok"))
        s.append(
            Message(
                role="assistant",
                content="checking",
                tool_uses=[
                    ToolUseBlock(tool_use_id="t1", tool_name="Bash", arguments={"command": "ls"})
                ],
            )
        )
        s.close()

        result = mgr.resume(sid)
        assert result is not None
        assert result.messages == []
        result.session.close()

# =========================================================================
# D2. 压缩边界的持久化 + 恢复时重新加载压缩后的状态
# =========================================================================

class TestCompactBoundaryRoundTrip:
    def test_make_and_parse_boundary_text_only(self) -> None:
        keep = [
            Message(role="user", content="recent question"),
            Message(role="assistant", content="recent answer"),
        ]
        rec = make_compact_boundary("the summary", keep)
        assert rec.type == RecordType.COMPACT_BOUNDARY
        assert rec.content["summary"] == "the summary"

        # JSONL 往返序列化（content 是一个 dict，必须能完整地序列化/反序列化）
        line = rec.to_jsonl()
        restored = SessionRecord.from_jsonl(line)
        assert restored is not None
        assert restored.type == RecordType.COMPACT_BOUNDARY

        summary, keep_msgs = parse_compact_boundary(restored)
        assert summary == "the summary"
        assert len(keep_msgs) == 2
        assert keep_msgs[0].role == "user"
        assert keep_msgs[0].content == "recent question"
        assert keep_msgs[1].role == "assistant"
        assert keep_msgs[1].content == "recent answer"

    def test_boundary_preserves_tool_pairs_in_keep(self) -> None:
        # 保留的尾部消息中包含 tool_use ↔ tool_result 配对，必须完整保留
        keep = [
            Message(
                role="assistant",
                content="running",
                tool_uses=[
                    ToolUseBlock(tool_use_id="t9", tool_name="Bash", arguments={"command": "ls"})
                ],
            ),
            Message(
                role="user",
                content="",
                tool_results=[ToolResultBlock(tool_use_id="t9", content="file.txt")],
            ),
            Message(role="assistant", content="done"),
        ]
        rec = make_compact_boundary("sum", keep)
        restored = SessionRecord.from_jsonl(rec.to_jsonl())
        _, keep_msgs = parse_compact_boundary(restored)
        assert len(keep_msgs) == 3
        assert keep_msgs[0].tool_uses[0].tool_use_id == "t9"
        assert keep_msgs[1].tool_results[0].tool_use_id == "t9"
        assert keep_msgs[1].tool_results[0].content == "file.txt"
        assert keep_msgs[2].content == "done"

    def test_parse_malformed_boundary_degrades(self) -> None:
        bad = SessionRecord(
            type=RecordType.COMPACT_BOUNDARY, content="not a dict",
            timestamp=datetime.now(timezone.utc),
        )
        summary, keep_msgs = parse_compact_boundary(bad)
        assert summary == ""
        assert keep_msgs == []

    def test_resume_ignores_compacted_jsonl_history(self, tmp_path: Path) -> None:
        """JSONL 只供人工查看，SessionManager 不再从中恢复消息。"""
        mgr = SessionManager(str(tmp_path))
        s = mgr.create()
        sid = s.session_id

        # 已被摘要掉的原始前缀——不应被重放。
        s.append(Message(role="user", content="OLD raw question one"))
        s.append(Message(role="assistant", content="OLD raw answer one"))
        s.append(Message(role="user", content="OLD raw question two"))
        s.append(Message(role="assistant", content="OLD raw answer two"))

        # 边界内联了摘要 + 原样保留的尾部消息。
        keep = [
            Message(role="user", content="KEPT recent question"),
            Message(role="assistant", content="KEPT recent answer"),
        ]
        s.append_record(make_compact_boundary("SUMMARY OF OLD STUFF", keep))

        # 边界之后的续写。
        s.append(Message(role="user", content="NEW followup"))
        s.append(Message(role="assistant", content="NEW reply"))
        s.close()

        result = mgr.resume(sid)
        assert result is not None
        assert result.messages == []
        result.session.close()

    def test_resume_ignores_multiple_jsonl_boundaries(self, tmp_path: Path) -> None:
        """JSONL 中有多少压缩边界都不会改变恢复结果。"""
        mgr = SessionManager(str(tmp_path))
        s = mgr.create()
        sid = s.session_id

        s.append(Message(role="user", content="gen0 raw"))
        s.append_record(make_compact_boundary("FIRST summary", [
            Message(role="user", content="gen1 kept"),
        ]))
        s.append(Message(role="assistant", content="between boundaries"))
        s.append_record(make_compact_boundary("SECOND summary", [
            Message(role="user", content="gen2 kept"),
        ]))
        s.append(Message(role="user", content="after second"))
        s.close()

        result = mgr.resume(sid)
        assert result is not None
        assert result.messages == []
        result.session.close()

    def test_resume_ignores_plain_jsonl_history(self, tmp_path: Path) -> None:
        """没有压缩边界的旧 JSONL 同样不会被恢复。"""
        mgr = SessionManager(str(tmp_path))
        s = mgr.create()
        sid = s.session_id
        s.append(Message(role="user", content="q1"))
        s.append(Message(role="assistant", content="a1"))
        s.append(Message(role="user", content="q2"))
        s.append(Message(role="assistant", content="a2"))
        s.close()

        result = mgr.resume(sid)
        assert result is not None
        assert result.messages == []
        result.session.close()

    def test_append_record_does_not_bump_message_count(self, tmp_path: Path) -> None:
        mgr = SessionManager(str(tmp_path))
        s = mgr.create()
        s.append(Message(role="user", content="hi"))
        before = s.meta.message_count
        s.append_record(make_compact_boundary("x", []))
        assert s.meta.message_count == before  # 边界只是一个标记，不算一轮对话
        s.close()

# =========================================================================
# E. 时间间隔提示消息
# =========================================================================

class TestTimeGapMessage:
    def test_no_gap_returns_none(self) -> None:
        recent = datetime.now(timezone.utc) - timedelta(hours=1)
        assert build_time_gap_message(recent) is None

    def test_gap_returns_message(self) -> None:
        old = datetime.now(timezone.utc) - timedelta(hours=48)
        msg = build_time_gap_message(old)
        assert msg is not None
        assert "代码可能有变更" in msg.content

# =========================================================================
# F. 会话元数据 SessionMeta
# =========================================================================

class TestSessionMeta:
    def test_save_and_load(self, tmp_path: Path) -> None:
        meta = SessionMeta(
            id="test_123",
            title="Test session",
            summary="A test",
            message_count=10,
            total_tokens=5000,
            input_tokens=4500,
            output_tokens=500,
        )
        path = tmp_path / "test.meta"
        meta.save(path)

        loaded = SessionMeta.load(path)
        assert loaded is not None
        assert loaded.id == "test_123"
        assert loaded.title == "Test session"
        assert loaded.message_count == 10
        assert loaded.input_tokens == 4500
        assert loaded.output_tokens == 500

    def test_load_old_metadata_derives_input_tokens_from_total(
        self, tmp_path: Path
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        path = tmp_path / "legacy.meta"
        path.write_text(
            '{"id":"legacy","total_tokens":42,"created_at":"'
            + now
            + '","last_active":"'
            + now
            + '"}',
            encoding="utf-8",
        )

        loaded = SessionMeta.load(path)

        assert loaded is not None
        assert loaded.input_tokens == 42
        assert loaded.output_tokens == 0

    def test_load_invalid_returns_none(self, tmp_path: Path) -> None:
        path = tmp_path / "bad.meta"
        path.write_text("not json", encoding="utf-8")
        assert SessionMeta.load(path) is None

# =========================================================================
# G. 记忆管理器 MemoryManager
# =========================================================================

class TestMemoryManager:
    def test_load_empty(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
        mgr = MemoryManager(str(tmp_path / "project"))
        assert mgr.load() == ""

    def test_load_merges_user_and_project(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

        user_mem = fake_home / ".mewcode" / "memories.md"
        user_mem.parent.mkdir(parents=True)
        user_mem.write_text("### 用户偏好\n- prefer spaces", encoding="utf-8")

        project_mem = tmp_path / "project" / ".mewcode" / "memories.md"
        project_mem.parent.mkdir(parents=True)
        project_mem.write_text("### 项目知识\n- uses PostgreSQL", encoding="utf-8")

        mgr = MemoryManager(str(tmp_path / "project"))
        result = mgr.load()
        assert "prefer spaces" in result
        assert "uses PostgreSQL" in result

    def test_clear(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

        user_mem = fake_home / ".mewcode" / "memories.md"
        user_mem.parent.mkdir(parents=True)
        user_mem.write_text("### 用户偏好\n- something", encoding="utf-8")

        project_mem = tmp_path / "project" / ".mewcode" / "memories.md"
        project_mem.parent.mkdir(parents=True)
        project_mem.write_text("### 项目知识\n- something", encoding="utf-8")

        mgr = MemoryManager(str(tmp_path / "project"))
        mgr.clear()
        assert mgr.load() == ""

    def test_get_display_text_empty(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
        mgr = MemoryManager(str(tmp_path / "project"))
        assert "没有任何自动记忆" in mgr.get_display_text()

    def test_write_memories_splits_correctly(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

        mgr = MemoryManager(str(tmp_path / "project"))
        mgr._write_memories(
            "### 用户偏好\n- use spaces\n\n"
            "### 纠正反馈\n- use mutex not channel\n\n"
            "### 项目知识\n- uses PostgreSQL\n\n"
            "### 参考资料\n- docs at example.com\n"
        )

        user_content = mgr._user_path.read_text(encoding="utf-8")
        assert "use spaces" in user_content
        assert "use mutex" in user_content
        assert "PostgreSQL" not in user_content

        project_content = mgr._project_path.read_text(encoding="utf-8")
        assert "uses PostgreSQL" in project_content
        assert "docs at example.com" in project_content
        assert "use spaces" not in project_content

    @pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are not Windows ACLs")
    def test_memory_files_are_private(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
        manager = MemoryManager(str(tmp_path / "project"))

        manager._write_memories("### 用户偏好\n- use spaces\n")

        assert stat.S_IMODE(manager.user_path.stat().st_mode) == 0o600

# =========================================================================
# H. 会话注入长期记忆 inject_long_term_memory
# =========================================================================

class TestConversationInjection:
    def test_inject_long_term_memory(self) -> None:
        conv = ConversationManager()
        conv.inject_environment("env info")
        conv.inject_long_term_memory("project rules", "user prefs")

        assert len(conv.history) == 2
        assert conv.history[0].content == "env info"
        assert "<system-reminder>" in conv.history[1].content
        assert "mewcodeMd" in conv.history[1].content
        assert "project rules" in conv.history[1].content
        assert "autoMemory" in conv.history[1].content
        assert "user prefs" in conv.history[1].content
        assert "currentDate" in conv.history[1].content
        assert conv.ltm_injected is True

    def test_inject_idempotent(self) -> None:
        conv = ConversationManager()
        conv.inject_long_term_memory("rules", "mems")
        conv.inject_long_term_memory("rules2", "mems2")
        assert sum(1 for m in conv.history if "<system-reminder>" in m.content) == 1

    def test_inject_instructions_only(self) -> None:
        conv = ConversationManager()
        conv.inject_long_term_memory("rules", "")
        assert len(conv.history) == 1
        assert "<system-reminder>" in conv.history[0].content
        assert "mewcodeMd" in conv.history[0].content
        assert "rules" in conv.history[0].content

    def test_inject_memories_only(self) -> None:
        conv = ConversationManager()
        conv.inject_long_term_memory("", "mems")
        assert len(conv.history) == 1
        assert "<system-reminder>" in conv.history[0].content
        assert "autoMemory" in conv.history[0].content
        assert "mems" in conv.history[0].content

    def test_inject_nothing(self) -> None:
        conv = ConversationManager()
        conv.inject_long_term_memory("", "")
        assert len(conv.history) == 0
        assert conv.ltm_injected is False

    def test_replace_history_resets_ltm(self) -> None:
        conv = ConversationManager()
        conv.inject_long_term_memory("rules", "mems")
        assert conv.ltm_injected is True
        conv.replace_history([])
        assert conv.ltm_injected is False

# =========================================================================
# I. 记忆抽取 prompt 的构造
# =========================================================================

class TestMemoryExtraction:
    def test_extraction_prompt_contains_categories(self, tmp_path: Path) -> None:
        from mewcode.memory.auto_memory import MEMORY_EXTRACTION_PROMPT

        assert "用户偏好" in MEMORY_EXTRACTION_PROMPT
        assert "纠正反馈" in MEMORY_EXTRACTION_PROMPT
        assert "项目知识" in MEMORY_EXTRACTION_PROMPT
        assert "参考资料" in MEMORY_EXTRACTION_PROMPT
        assert "不要重复添加" in MEMORY_EXTRACTION_PROMPT

    @pytest.mark.asyncio
    async def test_assistant_only_claims_are_not_memory_sources(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
        manager = MemoryManager(str(tmp_path / "project"))
        calls: list[str] = []

        class _Client:
            async def stream(self, conversation, *, system):
                del system
                calls.append(conversation.history[0].content)
                if False:
                    yield None

        conversation = ConversationManager(
            history=[Message(role="assistant", content="项目使用 PostgreSQL")]
        )

        await manager.extract(
            ScriptedChatModel(_Client()), conversation, "openai", session_id="session-a"
        )

        assert calls == []
        assert manager.load() == ""

    @pytest.mark.asyncio
    async def test_extraction_cursor_is_scoped_by_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from mewcode.tools.base import StreamEnd, TextDelta

        fake_home = tmp_path / "home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
        manager = MemoryManager(str(tmp_path / "project"))
        prompts: list[str] = []

        class _Client:
            async def stream(self, conversation, *, system):
                del system
                prompts.append(conversation.history[0].content)
                yield TextDelta('{"items": []}')
                yield StreamEnd("end_turn", 0, 0)

        await manager.extract(
            ScriptedChatModel(_Client()),
            ConversationManager(history=[Message(role="user", content="first")]),
            "openai",
            session_id="session-a",
        )
        await manager.extract(
            ScriptedChatModel(_Client()),
            ConversationManager(history=[Message(role="user", content="second")]),
            "openai",
            session_id="session-b",
        )

        assert len(prompts) == 2
        assert "second" in prompts[1]

    @pytest.mark.asyncio
    async def test_extraction_tracks_new_messages_after_history_shrinks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from mewcode.tools.base import StreamEnd, TextDelta

        fake_home = tmp_path / "home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
        manager = MemoryManager(str(tmp_path / "project"))
        prompts: list[str] = []

        class _Client:
            async def stream(self, conversation, *, system):
                del system
                prompts.append(conversation.history[0].content)
                yield TextDelta('{"items": []}')
                yield StreamEnd("end_turn", 0, 0)

        conversation = ConversationManager()
        for index in range(20):
            conversation.add_user_message(f"old message {index}")
        retained = conversation.history[-1]

        await manager.extract(
            ScriptedChatModel(_Client()), conversation, "openai", session_id="shrunk-session"
        )

        conversation.replace_history([retained])
        conversation.add_user_message("新的偏好：回答时先说结论")
        await manager.extract(
            ScriptedChatModel(_Client()), conversation, "openai", session_id="shrunk-session"
        )

        assert len(prompts) == 2
        assert "新的偏好：回答时先说结论" in prompts[1]
        assert "old message 19" not in prompts[1]

    @pytest.mark.asyncio
    async def test_extraction_requires_an_exact_user_source_quote(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from mewcode.tools.base import StreamEnd, TextDelta

        fake_home = tmp_path / "home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
        manager = MemoryManager(str(tmp_path / "project"))

        class _Client:
            async def stream(self, conversation, *, system):
                del conversation, system
                yield TextDelta(
                    '{"items": ['
                    '{"category":"用户偏好","content":"使用空格缩进",'
                    '"source_index":0,"source_quote":"我偏好使用空格缩进"},'
                    '{"category":"项目知识","content":"项目使用 PostgreSQL",'
                    '"source_index":0,"source_quote":"项目使用 PostgreSQL"}'
                    "]}"
                )
                yield StreamEnd("end_turn", 0, 0)

        await manager.extract(
            ScriptedChatModel(_Client()),
            ConversationManager(
                history=[Message(role="user", content="我偏好使用空格缩进")]
            ),
            "openai",
            session_id="session-a",
        )

        assert "使用空格缩进" in manager.user_path.read_text(encoding="utf-8")
        assert not manager.project_path.exists()


class TestMemoryInHomeDirectory:
    """Launching from the home directory makes both memory levels one file."""

    @pytest.fixture
    def manager(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MemoryManager:
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
        manager = MemoryManager(str(tmp_path))
        assert manager.user_path == manager.project_path
        return manager

    def test_project_memory_does_not_erase_user_preferences(self, manager: MemoryManager) -> None:
        manager._merge_memory_items([("用户偏好", "回答用中文")])
        manager._merge_memory_items([("项目知识", "项目用 Python 3.12")])
        manager._merge_memory_items([("纠正反馈", "不要跳过测试")])

        content = manager.user_path.read_text(encoding="utf-8")
        assert "- 回答用中文" in content
        assert "- 项目用 Python 3.12" in content
        assert "- 不要跳过测试" in content

    def test_one_extraction_with_both_levels_keeps_everything(self, manager: MemoryManager) -> None:
        manager._merge_memory_items([("用户偏好", "回答用中文"), ("参考资料", "https://example.com")])

        content = manager.user_path.read_text(encoding="utf-8")
        assert "- 回答用中文" in content
        assert "- https://example.com" in content

    def test_shared_file_is_loaded_once(self, manager: MemoryManager) -> None:
        manager._merge_memory_items([("用户偏好", "回答用中文")])

        assert manager.load().count("回答用中文") == 1
        assert manager.get_display_text().count("回答用中文") == 1
