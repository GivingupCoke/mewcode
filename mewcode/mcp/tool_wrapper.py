# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from __future__ import annotations

from typing import Any

from jsonschema import ValidationError as JSONSchemaValidationError
from jsonschema.validators import validator_for
from mcp import types as mcp_types
from pydantic import BaseModel, ConfigDict, create_model, model_validator

from mewcode.mcp.client import MCPClient
from mewcode.permissions.mcp_policy import (
    MCPToolAssessment,
    MCPToolHints,
    MCPToolIdentity,
    canonical_mcp_tool_name,
    mcp_server_fingerprint,
    mcp_tool_definition_fingerprint,
)
from mewcode.tools.base import Tool, ToolResult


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

    return create_model(
        f"{tool_name}Params",
        __config__=ConfigDict(extra="allow", json_schema_extra=input_schema),
        __validators__={"validate_json_schema": validate_json_schema},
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
            if hasattr(resource, "text"):
                parts.append(resource.text)
            else:
                parts.append(f"[binary resource: {resource.uri}]")
    return "\n".join(parts) if parts else "(no output)"


class MCPToolWrapper(Tool):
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


    def get_schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self._input_schema,
        }


    async def execute(self, params: BaseModel) -> ToolResult:
        if not self._client.is_alive:
            try:
                await self._client.connect()
            except Exception as e:
                return ToolResult(
                    output=f"MCP server '{self._server_name}' reconnect failed: {e}",
                    is_error=True,
                )

        try:
            result = await self._client.call_tool(
                self._tool_def.name, params.model_dump(exclude_unset=True)
            )
        except Exception as e:
            self._client._alive = False
            return ToolResult(
                output=f"MCP tool call failed: {e}",
                is_error=True,
            )

        text = _extract_text(result.content)
        is_error = _compat_field(result, "is_error", "isError", False)
        return ToolResult(output=text, is_error=bool(is_error))
