# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from mewcode.config import MCPServerConfig
from mewcode.mcp.client import MCPClient
from mewcode.mcp.tool_wrapper import MCPToolWrapper
from mewcode.permissions.mcp_policy import (
    MCPServerIdentity,
    MCPToolPolicy,
    mcp_server_fingerprint,
)
from mewcode.tools import ToolRegistry
from mewcode.sandbox import SandboxBackend, SandboxPolicy

logger = logging.getLogger(__name__)

MCPServerTrustCallback = Callable[
    [str, MCPServerConfig, str], Awaitable[bool]
]


class MCPManager:


    def __init__(
        self,
        policy: MCPToolPolicy | None = None,
        *,
        sandbox_backend: SandboxBackend | None = None,
        sandbox_policy: SandboxPolicy | None = None,
    ) -> None:
        if (sandbox_backend is None) != (sandbox_policy is None):
            raise ValueError(
                "stdio MCP sandbox requires both a backend and a policy"
            )
        self._configs: dict[str, MCPServerConfig] = {}
        self._clients: dict[str, MCPClient] = {}
        self._policy = policy or MCPToolPolicy()
        self._sandbox_backend = sandbox_backend
        self._sandbox_policy = sandbox_policy

    @property
    def sandbox_backend(self) -> SandboxBackend | None:
        return self._sandbox_backend

    def _new_client(self, config: MCPServerConfig) -> MCPClient:
        if self._sandbox_backend is None and self._sandbox_policy is None:
            return MCPClient(config)
        return MCPClient(
            config,
            sandbox_backend=self._sandbox_backend,
            sandbox_policy=self._sandbox_policy,
        )

    async def rebind_sandbox(self, policy: SandboxPolicy) -> None:
        """Restart live stdio clients before applying a changed sandbox boundary."""
        if self._sandbox_backend is None:
            raise RuntimeError("MCP manager has no sandbox backend")
        if policy == self._sandbox_policy:
            return
        self._sandbox_policy = policy
        for name, client in self._clients.items():
            config = self._configs.get(name)
            if config is not None and not config.is_stdio:
                continue
            await client.close()
            client.set_sandbox_boundary(self._sandbox_backend, policy)


    def load_configs(self, configs: list[MCPServerConfig]) -> None:
        for cfg in configs:
            self._configs[cfg.name] = cfg


    async def register_all_tools(
        self,
        registry: ToolRegistry,
        *,
        request_server_trust: MCPServerTrustCallback | None = None,
    ) -> list[str]:
        errors: list[str] = []
        for name, config in self._configs.items():
            fingerprint = mcp_server_fingerprint(config)
            identity = MCPServerIdentity(name, fingerprint)
            trust_state = self._policy.server_trust_state(identity)
            if trust_state == "deny":
                msg = f"MCP server '{name}' is explicitly not trusted"
                logger.warning(msg)
                errors.append(msg)
                continue
            if trust_state == "ask":
                if request_server_trust is None:
                    msg = f"MCP server '{name}' requires trust confirmation"
                    logger.warning(msg)
                    errors.append(msg)
                    continue
                try:
                    approved = await request_server_trust(
                        name, config, fingerprint
                    )
                except Exception as exc:
                    msg = (
                        f"MCP server '{name}' trust confirmation failed: {exc}"
                    )
                    logger.warning(msg)
                    errors.append(msg)
                    continue
                if not approved:
                    msg = f"MCP server '{name}' trust was declined"
                    logger.warning(msg)
                    errors.append(msg)
                    continue
                if not self._policy.trust_server(identity):
                    logger.warning(
                        "Could not persist trust for MCP server '%s'; "
                        "connection is trusted for this session only",
                        name,
                    )
            try:
                client = self._new_client(config)
                await client.connect()
                self._clients[name] = client

                tools = await client.list_tools()
                for tool_def in tools:
                    wrapper = MCPToolWrapper(
                        name,
                        tool_def,
                        client,
                        server_fingerprint=fingerprint,
                    )
                    registry.register(wrapper)
                    logger.info("Registered MCP tool: %s", wrapper.name)

            except Exception as e:
                msg = f"MCP server '{name}': {e}"
                logger.warning(msg)
                errors.append(msg)

        return errors


    async def get_client(self, name: str) -> MCPClient | None:
        config = self._configs.get(name)
        if config is None:
            return None
        fingerprint = mcp_server_fingerprint(config)
        if not self._policy.server_is_trusted(name, fingerprint):
            return None
        client = self._clients.get(name)
        if client is None:
            client = self._new_client(config)
            await client.connect()
            self._clients[name] = client
            return client

        if not client.is_alive:
            logger.info("Reconnecting MCP server '%s'", name)
            await client.close()
            client = self._new_client(self._configs[name])
            await client.connect()
            self._clients[name] = client

        return client


    async def shutdown(self) -> None:
        for name, client in self._clients.items():
            try:
                await client.close()
                logger.info("MCP server '%s' closed", name)
            except Exception:
                logger.debug("Error closing MCP server '%s'", name, exc_info=True)
        self._clients.clear()
