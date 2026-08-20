# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from __future__ import annotations

import logging
import os
from contextlib import AsyncExitStack
from typing import Any

import httpx
from mcp import ClientSession, types
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client

from mewcode.config import MCPServerConfig, build_child_env, resolve_env_vars
from mewcode.sandbox import SandboxBackend, SandboxPolicy

logger = logging.getLogger(__name__)


class MCPClient:
    def __init__(
        self,
        config: MCPServerConfig,
        *,
        sandbox_backend: SandboxBackend | None = None,
        sandbox_policy: SandboxPolicy | None = None,
    ) -> None:
        if config.is_stdio and sandbox_backend is None and sandbox_policy is None:
            raise ValueError("stdio MCP requires an explicit sandbox boundary")
        if (sandbox_backend is None) != (sandbox_policy is None):
            raise ValueError(
                "stdio MCP sandbox requires both a backend and a policy"
            )
        self.config = config
        self.name = config.name
        self._session: ClientSession | None = None
        self._stack: AsyncExitStack | None = None
        self._alive = False
        self._sandbox_backend = sandbox_backend
        self._sandbox_policy = sandbox_policy


    @property
    def is_alive(self) -> bool:
        return self._alive


    async def connect(self) -> None:
        if self._alive:
            return

        self._stack = AsyncExitStack()
        await self._stack.__aenter__()

        try:
            if self.config.is_stdio:
                read, write = await self._connect_stdio()
            else:
                read, write = await self._connect_http()

            session = await self._stack.enter_async_context(
                ClientSession(read, write)
            )
            await session.initialize()
            self._session = session
            self._alive = True
            logger.info("MCP server '%s' connected", self.name)
        except Exception:
            await self._cleanup_stack()
            raise


    async def _connect_stdio(self) -> tuple[Any, Any]:
        assert self._stack is not None
        assert self.config.command is not None

        params = self._stdio_parameters()
        devnull = open(os.devnull, "w")
        self._stack.callback(devnull.close)
        read, write = await self._stack.enter_async_context(
            stdio_client(params, errlog=devnull)
        )
        return read, write

    def _stdio_parameters(self) -> StdioServerParameters:
        assert self.config.command is not None
        argv = (self.config.command, *self.config.args)
        cwd = None
        if self._sandbox_policy is not None and self._sandbox_backend is not None:
            workspace = self._sandbox_policy.workspace_roots[0]
            argv = self._sandbox_backend.build_command(
                argv,
                policy=self._sandbox_policy,
                cwd=workspace,
            )
            cwd = str(workspace)
        return StdioServerParameters(
            command=argv[0],
            args=list(argv[1:]),
            env=build_child_env(self.config.env),
            cwd=cwd,
        )

    def set_sandbox_boundary(
        self,
        backend: SandboxBackend | None,
        policy: SandboxPolicy | None,
    ) -> None:
        if (backend is None) != (policy is None):
            raise ValueError(
                "stdio MCP sandbox requires both a backend and a policy"
            )
        if self._alive:
            raise RuntimeError(
                "cannot replace the stdio MCP sandbox while the client is connected"
            )
        self._sandbox_backend = backend
        self._sandbox_policy = policy

    async def _connect_http(self) -> tuple[Any, Any]:
        assert self._stack is not None
        assert self.config.url is not None

        resolved_headers = {
            k: resolve_env_vars(v) for k, v in self.config.headers.items()
        }
        http_client = httpx.AsyncClient(
            headers=resolved_headers,
            follow_redirects=True,
        )
        await self._stack.enter_async_context(http_client)

        result = await self._stack.enter_async_context(
            streamable_http_client(self.config.url, http_client=http_client)
        )
        read, write = result[0], result[1]
        return read, write


    async def list_tools(self) -> list[types.Tool]:
        assert self._session is not None
        result = await self._session.list_tools()
        return list(result.tools)


    async def call_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> types.CallToolResult:
        assert self._session is not None
        return await self._session.call_tool(name, arguments)

    async def close(self) -> None:
        self._alive = False
        self._session = None
        await self._cleanup_stack()

    async def _cleanup_stack(self) -> None:
        if self._stack is not None:
            try:
                await self._stack.__aexit__(None, None, None)
            except RuntimeError as e:
                if "cancel scope" in str(e):
                    logger.debug("Cancel scope cleanup (expected during shutdown): %s", e)
                else:
                    raise
            except Exception:
                logger.debug("Error closing stack for '%s'", self.name, exc_info=True)
            self._stack = None
