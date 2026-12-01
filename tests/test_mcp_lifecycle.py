"""A connection is opened and closed by one task, whoever asks for it."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from mewcode.config import MCPServerConfig
from mewcode.mcp.client import MCPClient
from mewcode.mcp.manager import MCPManager
from mewcode.mcp.tool_wrapper import MCPToolWrapper
from mewcode.sandbox import SandboxPolicy
from mewcode.sandbox.backend import UnsandboxedBackend
from tests.test_mcp import _process_running

_SERVER = """
import os, sys, time
from mcp.server.fastmcp import FastMCP
import anyio
open(os.path.join(os.path.dirname(__file__), "starts.log"), "a").write(f"{os.getpid()}\\n")
s = FastMCP("life")
@s.tool()
def pid() -> int:
    return os.getpid()
@s.tool()
async def slow() -> str:
    open(os.path.join(os.path.dirname(__file__), "slow.log"), "a").write("x")
    await anyio.sleep(60)
    return "done"
s.run()
"""


def _policy(tmp_path: Path, name: str) -> SandboxPolicy:
    for directory in (tmp_path / name, tmp_path / "session-tmp"):
        directory.mkdir(exist_ok=True)
    return SandboxPolicy(
        workspace_roots=(tmp_path / name,), session_tmp=tmp_path / "session-tmp"
    )


async def _connected(tmp_path: Path) -> tuple[MCPManager, MCPClient, dict]:
    script = tmp_path / "life_server.py"
    script.write_text(_SERVER, encoding="utf-8")
    manager = MCPManager(
        sandbox_backend=UnsandboxedBackend(), sandbox_policy=_policy(tmp_path, "ws")
    )
    config = MCPServerConfig(name="life", command=sys.executable, args=[str(script)])
    manager.load_configs([config])
    client = manager._new_client(config)
    await client.connect()
    manager._clients["life"] = client
    wrappers = {t.name: MCPToolWrapper("life", t, client) for t in await client.list_tools()}
    return manager, client, wrappers


async def _call(wrapper):
    return await wrapper.execute_authorized(wrapper.params_model())


def _starts(tmp_path: Path) -> list[int]:
    return [int(line) for line in (tmp_path / "starts.log").read_text().split()]


def _run(scenario) -> None:
    """Run in a fresh loop: a leaked cancellation must fail the test, not pytest."""

    async def bounded():
        await asyncio.wait_for(scenario(), timeout=25)
        await asyncio.sleep(0.1)

    try:
        asyncio.run(bounded())
    except asyncio.CancelledError:
        pytest.fail("closing the MCP connection cancelled the calling task")


async def _in_task(coro):
    task = asyncio.create_task(coro)
    await asyncio.wait({task})
    await asyncio.sleep(0.1)
    return task.result()


def test_shutdown_does_not_cancel_the_session(tmp_path: Path) -> None:
    async def scenario():
        manager, _client, _wrappers = await _connected(tmp_path)
        await manager.shutdown()
        await asyncio.sleep(0.1)
        assert not any(_process_running(pid) for pid in _starts(tmp_path))

    _run(scenario)


def test_sandbox_rebind_in_another_task_keeps_the_session(tmp_path: Path) -> None:
    async def scenario():
        manager, _client, wrappers = await _connected(tmp_path)
        before = (await _call(wrappers["pid"])).output
        await _in_task(manager.rebind_sandbox(_policy(tmp_path, "other")))
        after = await _call(wrappers["pid"])
        assert after.is_error is False and after.output != before
        await manager.shutdown()

    _run(scenario)


def test_reconnect_in_a_tool_task_keeps_the_session(tmp_path: Path) -> None:
    async def scenario():
        manager, client, wrappers = await _connected(tmp_path)
        client.mark_unavailable()
        assert (await _in_task(_call(wrappers["pid"]))).is_error is False
        assert not _process_running(_starts(tmp_path)[0])
        await manager.shutdown()

    _run(scenario)


def test_parallel_calls_reconnect_only_once(tmp_path: Path) -> None:
    async def scenario():
        manager, client, wrappers = await _connected(tmp_path)
        client.mark_unavailable()
        results = await asyncio.gather(*(_call(wrappers["pid"]) for _ in range(4)))
        assert [r.is_error for r in results] == [False] * 4
        assert len(_starts(tmp_path)) == 2
        await manager.shutdown()

    _run(scenario)


@pytest.mark.parametrize("how", ["close", "rebind"])
def test_closing_ends_a_call_in_flight_as_unknown(tmp_path: Path, how: str) -> None:
    async def scenario():
        manager, client, wrappers = await _connected(tmp_path)
        call = asyncio.create_task(_call(wrappers["slow"]))
        while not (tmp_path / "slow.log").exists():
            await asyncio.sleep(0.02)
        if how == "close":
            await client.close()
        else:
            await manager.rebind_sandbox(_policy(tmp_path, "other"))
        result = await asyncio.wait_for(call, timeout=5)
        assert result.is_error is True and result.outcome == "unknown"
        await manager.shutdown()

    _run(scenario)


def test_late_failure_of_old_call_does_not_break_the_new_connection(tmp_path: Path) -> None:
    async def scenario():
        manager, client, wrappers = await _connected(tmp_path)
        call = asyncio.create_task(_call(wrappers["slow"]))
        while not (tmp_path / "slow.log").exists():
            await asyncio.sleep(0.02)
        client.mark_unavailable()
        assert (await _call(wrappers["pid"])).is_error is False
        await asyncio.wait_for(call, timeout=5)
        await _call(wrappers["pid"])
        assert len(_starts(tmp_path)) == 2
        await manager.shutdown()

    _run(scenario)


def test_cancelling_connect_cleans_up_and_allows_retry() -> None:
    async def scenario():
        client = MCPClient(MCPServerConfig(name="slow", url="https://example.test/mcp"))

        async def blocked():
            await asyncio.sleep(60)

        client._connect_http = AsyncMock(side_effect=blocked)
        task = asyncio.create_task(client.connect())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert client.is_alive is False
        assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task()
                    and "mcp-connection" in t.get_name()]
        client._connect_http = AsyncMock(side_effect=OSError("refused"))
        with pytest.raises(OSError, match="refused"):
            await client.connect()

    _run(scenario)
