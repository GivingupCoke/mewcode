import asyncio
from unittest.mock import AsyncMock

import pytest


@pytest.fixture
def fake_process_ownership(monkeypatch):
    """Interpreter/permission unit tests mock execution, including ownership.

    Real subprocess ownership is covered by test_process_lifecycle instead.
    """
    async def spawn(argv, **kwargs):
        return await asyncio.create_subprocess_exec(*argv, **kwargs), None

    monkeypatch.setattr("mewcode.sandbox.executor.spawn_process", spawn)
    monkeypatch.setattr("mewcode.sandbox.executor.wait_process_tree_exit", lambda process, **_: process.wait())
    monkeypatch.setattr("mewcode.sandbox.executor.terminate_process_tree", AsyncMock(return_value=True))
