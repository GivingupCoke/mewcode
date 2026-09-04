from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from mewcode.commands.handlers.rewind import _handle_rewind
from mewcode.conversation import ConversationManager
from mewcode.filehistory import FileHistory


def record(history, path, text):
    history.begin_request(0, text)
    with history.edit(str(path), text):
        path.write_text(text, encoding="utf-8")
    history.make_snapshot(1, "done")


def context(history, args):
    return SimpleNamespace(agent=SimpleNamespace(file_history=history), args=args,
                           ui=SimpleNamespace(add_system_message=MagicMock()),
                           conversation=ConversationManager())


@pytest.mark.asyncio
async def test_removed_checkpoint_number_is_not_reused(tmp_path):
    history = FileHistory(str(tmp_path), "test", max_snapshots=1)
    path = tmp_path / "A.py"
    record(history, path, "one")
    record(history, path, "two")
    ctx = context(history, "1 3")
    await _handle_rewind(ctx)
    assert path.read_text() == "two"
    assert "已不存在" in ctx.ui.add_system_message.call_args.args[0]
    ctx.args = "2 3"
    await _handle_rewind(ctx)
    assert path.read_text() == "one"


@pytest.mark.asyncio
async def test_changed_conversation_blocks_both_restore_before_file_write(tmp_path):
    history = FileHistory(str(tmp_path), "test")
    path = tmp_path / "A.py"
    path.write_text("before")
    record(history, path, "change A")
    ctx = context(history, "1 1")
    ctx.conversation.add_user_message("compacted conversation")
    await _handle_rewind(ctx)
    assert path.read_text() == "change A"
    assert ctx.conversation.history[0].content == "compacted conversation"
    assert "仅回退文件" in ctx.ui.add_system_message.call_args.args[0]
