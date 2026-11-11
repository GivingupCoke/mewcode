from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from jsonschema import ValidationError as JSONSchemaValidationError
from jsonschema.validators import validator_for
import httpx
from mcp import types as mcp_types
from mcp.shared.exceptions import McpError
from pydantic import BaseModel, ConfigDict, create_model, model_validator

from mewcode.mcp.client import MCPClient
from mewcode.runtime.cancellation import CancellationResult, CancellationStatus
from mewcode.permissions.mcp_policy import (
    MCPToolAssessment,
    MCPToolHints,
    MCPToolIdentity,
    canonical_mcp_tool_name,
    mcp_server_fingerprint,
    mcp_tool_definition_fingerprint,
)
from mewcode.tools.base import Tool, ToolExecutionContext, ToolResult


# 只有这两类协议错误说明连接本身已失效；其他 JSON-RPC 错误（如参数无效、
# 未知工具）由仍然健康的服务返回，不应触发重连。
_CONNECTION_FAILURE_CODES = frozenset(
    {mcp_types.CONNECTION_CLOSED, httpx.codes.REQUEST_TIMEOUT}
)


def _is_connection_failure(error: McpError) -> bool:
    return error.error.code in _CONNECTION_FAILURE_CODES


def _compat_field(
    value: Any,
    snake_name: str,
    camel_name: str,
    default: Any = None,
) -> Any:
    """Read MCP SDK fields across snake_case and legacy camelCase versions."""
    return getattr(value, snake_name, getattr(value, camel_name, default))


def _build_params_model(
    tool_name: str, input_schema: dict[str, Any]
) -> type[BaseModel]:
    properties = input_schema.get("properties", {})
    required = set(input_schema.get("required", []))

    validator_class = validator_for(input_schema)
    validator_class.check_schema(input_schema)
    schema_validator = validator_class(input_schema)

    @model_validator(mode="after")
    def validate_json_schema(model: BaseModel) -> BaseModel:
        try:
            schema_validator.validate(model.model_dump(exclude_unset=True))
        except JSONSchemaValidationError as exc:
            raise ValueError(exc.message) from exc
        return model

    field_definitions: dict[str, Any] = {}
    for name in properties:
        if name in required:
            field_definitions[name] = (Any, ...)
        else:
            field_definitions[name] = (Any, None)

    validators: Any = {"validate_json_schema": validate_json_schema}
    return create_model(
        f"{tool_name}Params",
        __config__=ConfigDict(extra="allow", json_schema_extra=input_schema),
        __validators__=validators,
        **field_definitions,
    )


def _extract_text(content: list[Any]) -> str:
    parts: list[str] = []
    for block in content:
        if isinstance(block, mcp_types.TextContent):
            parts.append(block.text)
        elif isinstance(block, mcp_types.ImageContent):
            mime_type = _compat_field(block, "mime_type", "mimeType", "unknown")
            parts.append(f"[image: {mime_type}]")
        elif isinstance(block, mcp_types.EmbeddedResource):
            resource = block.resource
            text = getattr(resource, "text", None)
            if isinstance(text, str):
                parts.append(text)
            else:
                parts.append(f"[binary resource: {resource.uri}]")
    return "\n".join(parts) if parts else "(no output)"


class MCPToolWrapper(Tool[BaseModel]):
    def __init__(
        self,
        server_name: str,
        tool_def: mcp_types.Tool,
        client: MCPClient,
        server_fingerprint: str | None = None,
        assessment: MCPToolAssessment | None = None,
    ) -> None:
        self._server_name = server_name
        self._tool_def = tool_def
        self._client = client
        client_config = getattr(client, "config", None)
        fingerprint = server_fingerprint or (
            mcp_server_fingerprint(client_config)
            if client_config is not None
            else f"unbound:{server_name}"
        )
        self.name = canonical_mcp_tool_name(server_name, tool_def.name)
        self.description = tool_def.description or tool_def.name
        self.category = "command"
        self.authorization_kind = "mcp"
        self.is_concurrency_safe = False
        self.should_defer = True
        input_schema = _compat_field(tool_def, "input_schema", "inputSchema", {})
        self.params_model = _build_params_model(tool_def.name, input_schema)
        self._input_schema = input_schema
        self.mcp_identity = MCPToolIdentity(
            server=server_name,
            tool=tool_def.name,
            server_fingerprint=fingerprint,
            tool_definition_fingerprint=mcp_tool_definition_fingerprint(tool_def),
        )
        self.mcp_assessment = assessment or MCPToolAssessment()
        annotations = tool_def.annotations
        self.mcp_hints = MCPToolHints(
            read_only=(
                _compat_field(annotations, "read_only_hint", "readOnlyHint")
                if annotations is not None
                else None
            ),
            destructive=(
                _compat_field(annotations, "destructive_hint", "destructiveHint")
                if annotations is not None
                else None
            ),
            idempotent=(
                _compat_field(annotations, "idempotent_hint", "idempotentHint")
                if annotations is not None
                else None
            ),
            open_world=(
                _compat_field(annotations, "open_world_hint", "openWorldHint")
                if annotations is not None
                else None
            ),
        )

    @property
    def mcp_tool_name(self) -> str:
        return self._tool_def.name

    @property
    def last_cancellation(self) -> CancellationResult | None:
        return self._client.last_cancellation


    def get_schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self._input_schema,
        }


    async def execute(self, params: BaseModel) -> ToolResult:
        return await self.execute_authorized(params)

    async def execute_authorized(
        self,
        params: BaseModel,
        context: ToolExecutionContext | None = None,
    ) -> ToolResult:
        if context is not None and context.sandbox_policy is not None:
            try:
                self._client.validate_execution_policy(context.sandbox_policy)
            except RuntimeError as exc:
                return ToolResult(output=str(exc), is_error=True)
        if not self._client.is_alive:
            try:
                await self._client.connect()
            except Exception as e:
                return ToolResult(
                    output=f"MCP server '{self._server_name}' reconnect failed: {e}",
                    is_error=True,
                )

        try:
            progress_callback: Callable[
                [float, float | None, str | None], Awaitable[None]
            ] | None = None
            if context is not None and context.activity_callback is not None:
                activity_callback = context.activity_callback

                async def report_progress(
                    progress: float,
                    total: float | None,
                    message: str | None,
                ) -> None:
                    detail = message or (
                        f"progress {progress:g}/{total:g}"
                        if total is not None
                        else f"progress {progress:g}"
                    )
                    reported = activity_callback(detail)
                    if reported is not None:
                        await reported

                progress_callback = report_progress

            arguments = params.model_dump(exclude_unset=True)
            if progress_callback is None:
                result = await self._client.call_tool(
                    self._tool_def.name, arguments
                )
            else:
                result = await self._client.call_tool(
                    self._tool_def.name,
                    arguments,
                    progress_callback=progress_callback,
                )
        except asyncio.CancelledError:
            if self._client.last_cancellation is None:
                self._client.last_cancellation = CancellationResult(
                    CancellationStatus.UNKNOWN,
                    message="The MCP cancellation result was not confirmed",
                    remote=True,
                )
            raise
        except McpError as e:
            if _is_connection_failure(e):
                self._client.mark_unavailable()
            return ToolResult(
                output=f"MCP tool call failed: {e}",
                is_error=True,
            )
        except Exception as e:
            self._client.mark_unavailable()
            return ToolResult(
                output=f"MCP tool call failed: {e}",
                is_error=True,
            )

        text = _extract_text(result.content)
        is_error = _compat_field(result, "is_error", "isError", False)
        return ToolResult(output=text, is_error=bool(is_error))


class _RemoteTaskParams(BaseModel):
    task_id: str


class MCPRemoteTaskStatusTool(Tool[_RemoteTaskParams]):
    category = "read"
    is_concurrency_safe = False

    def __init__(self, server_name: str, client: MCPClient) -> None:
        self.name = canonical_mcp_tool_name(server_name, "task_status")
        self.description = (
            f"Query a persistent remote task on MCP server '{server_name}'."
        )
        self.params_model = _RemoteTaskParams
        self._client = client

    async def execute(self, params: _RemoteTaskParams) -> ToolResult:
        result = await self._client.query_remote_task(params.task_id)
        message = f"Task {result.taskId}: {result.status}"
        if result.statusMessage:
            message += f"\n{result.statusMessage}"
        return ToolResult(message)


class MCPRemoteTaskCancelTool(Tool[_RemoteTaskParams]):
    category = "command"
    is_concurrency_safe = False

    def __init__(self, server_name: str, client: MCPClient) -> None:
        self.name = canonical_mcp_tool_name(server_name, "task_cancel")
        self.description = (
            f"Request cancellation of a persistent remote task on MCP server "
            f"'{server_name}'."
        )
        self.params_model = _RemoteTaskParams
        self._client = client

    async def execute(self, params: _RemoteTaskParams) -> ToolResult:
        outcome = await self._client.cancel_remote_task(params.task_id)
        return ToolResult(
            outcome.llm_text(self.name),
            is_error=outcome.status
            not in {CancellationStatus.CONFIRMED, CancellationStatus.COMPLETED},
        )
