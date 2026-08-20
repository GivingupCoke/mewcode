"""Independent authorization policy for external MCP tool calls."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from mewcode.permissions.modes import DecisionEffect, PermissionMode

MCPApproval = Literal["auto", "prompt", "writes", "allow", "deny", "forbidden"]
MCPEffect = Literal["read", "write", "destructive", "unknown"]
MCPServerTrustState = Literal["allow", "deny", "ask"]


@dataclass(frozen=True)
class MCPServerIdentity:
    server: str
    server_fingerprint: str


@dataclass(frozen=True)
class MCPToolIdentity:
    server: str
    tool: str
    server_fingerprint: str


@dataclass(frozen=True)
class MCPToolHints:
    read_only: bool | None = None
    destructive: bool | None = None
    idempotent: bool | None = None
    open_world: bool | None = None


@dataclass(frozen=True)
class MCPToolPolicyConfig:
    effect: MCPEffect = "unknown"
    approval: MCPApproval = "auto"


@dataclass(frozen=True)
class MCPServerPolicyConfig:
    # None means no explicit config decision: require first-connection confirmation.
    trusted: bool | None = None
    default_approval: MCPApproval = "prompt"
    tools: dict[str, MCPToolPolicyConfig] = field(default_factory=dict)


@dataclass(frozen=True)
class MCPPolicyConfig:
    default_approval: MCPApproval = "prompt"
    servers: dict[str, MCPServerPolicyConfig] = field(default_factory=dict)


@dataclass(frozen=True)
class MCPPolicyDecision:
    effect: DecisionEffect
    reason: str
    persistence_allowed: bool = False


def canonical_mcp_tool_name(server: str, tool: str) -> str:
    """UI/registry name only; authorization always uses MCPToolIdentity."""
    return f"mcp__{server}__{tool}"


def mcp_server_fingerprint(config: Any) -> str:
    """Bind persisted approval to a connection target without storing secrets."""
    if getattr(config, "command", None):
        command = str(config.command)
        resolved = shutil.which(command) or command
        identity = {
            "transport": "stdio",
            "command": os.path.normcase(str(Path(resolved).expanduser().resolve(strict=False))),
            "args": list(getattr(config, "args", ()) or ()),
        }
    else:
        identity = {
            "transport": "http",
            "url": str(getattr(config, "url", "") or ""),
        }
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


class MCPServerTrustStore:
    """User-owned first-connection trust bound to the MCP connection target."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path or (Path.home() / ".mewcode" / "mcp-trust.yaml"))

    def load_trusted(self) -> set[MCPServerIdentity]:
        if not self.path.is_file():
            return set()
        try:
            raw = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError):
            return set()
        entries = raw.get("servers", []) if isinstance(raw, dict) else []
        trusted: set[MCPServerIdentity] = set()
        if not isinstance(entries, list):
            return trusted
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("decision") != "trust":
                continue
            server = entry.get("server")
            fingerprint = entry.get("server_fingerprint")
            if all(
                isinstance(value, str) and value
                for value in (server, fingerprint)
            ):
                trusted.add(MCPServerIdentity(server, fingerprint))
        return trusted

    def is_trusted(self, identity: MCPServerIdentity) -> bool:
        return identity in self.load_trusted()

    def append_trust(self, identity: MCPServerIdentity) -> bool:
        trusted = self.load_trusted()
        if identity in trusted:
            return True
        trusted.add(identity)
        entries = [
            {
                "server": item.server,
                "server_fingerprint": item.server_fingerprint,
                "decision": "trust",
            }
            for item in sorted(
                trusted,
                key=lambda item: (item.server, item.server_fingerprint),
            )
        ]
        payload = yaml.safe_dump(
            {"version": 1, "servers": entries},
            allow_unicode=True,
            sort_keys=False,
        )
        temporary: str | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(
                prefix="mcp-trust-", suffix=".tmp", dir=self.path.parent
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        except OSError:
            return False
        finally:
            if temporary is not None and os.path.exists(temporary):
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
        return True


class MCPRuleStore:
    """User-owned persistent MCP approvals; arguments and credentials are never stored."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path or (Path.home() / ".mewcode" / "mcp-rules.yaml"))

    def load_allowed(self) -> set[MCPToolIdentity]:
        if not self.path.is_file():
            return set()
        try:
            raw = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError):
            return set()
        entries = raw.get("rules", []) if isinstance(raw, dict) else []
        allowed: set[MCPToolIdentity] = set()
        if not isinstance(entries, list):
            return allowed
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("decision") != "allow":
                continue
            server = entry.get("server")
            tool = entry.get("tool")
            fingerprint = entry.get("server_fingerprint")
            if all(isinstance(value, str) and value for value in (server, tool, fingerprint)):
                allowed.add(MCPToolIdentity(server, tool, fingerprint))
        return allowed

    def append_allow(self, identity: MCPToolIdentity) -> bool:
        allowed = self.load_allowed()
        if identity in allowed:
            return True
        allowed.add(identity)
        entries = [
            {
                "server": item.server,
                "tool": item.tool,
                "server_fingerprint": item.server_fingerprint,
                "decision": "allow",
            }
            for item in sorted(
                allowed,
                key=lambda item: (item.server, item.tool, item.server_fingerprint),
            )
        ]
        payload = yaml.safe_dump(
            {"version": 1, "rules": entries},
            allow_unicode=True,
            sort_keys=False,
        )
        temporary: str | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(
                prefix="mcp-rules-", suffix=".tmp", dir=self.path.parent
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        except OSError:
            return False
        finally:
            if temporary is not None and os.path.exists(temporary):
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
        return True


class MCPToolPolicy:
    def __init__(
        self,
        config: MCPPolicyConfig | None = None,
        *,
        rule_store: MCPRuleStore | None = None,
        server_trust_store: MCPServerTrustStore | None = None,
    ) -> None:
        self.config = config or MCPPolicyConfig()
        self.rule_store = rule_store or MCPRuleStore()
        self.server_trust_store = server_trust_store or MCPServerTrustStore()
        self._session_allowed: set[MCPToolIdentity] = set()
        self._session_trusted_servers: set[MCPServerIdentity] = set()

    def server_trust_state(
        self, identity: MCPServerIdentity
    ) -> MCPServerTrustState:
        server_config = self.config.servers.get(identity.server)
        if server_config is not None and server_config.trusted is not None:
            return "allow" if server_config.trusted else "deny"
        if (
            identity in self._session_trusted_servers
            or self.server_trust_store.is_trusted(identity)
        ):
            return "allow"
        return "ask"

    def server_is_trusted(
        self, server: str, server_fingerprint: str
    ) -> bool:
        return self.server_trust_state(
            MCPServerIdentity(server, server_fingerprint)
        ) == "allow"

    def trust_server(self, identity: MCPServerIdentity) -> bool:
        self._session_trusted_servers.add(identity)
        return self.server_trust_store.append_trust(identity)

    def allow_for_session(self, identity: MCPToolIdentity) -> None:
        self._session_allowed.add(identity)

    def allow_always(self, identity: MCPToolIdentity) -> bool:
        return self.rule_store.append_allow(identity)

    def evaluate(
        self,
        identity: MCPToolIdentity,
        hints: MCPToolHints,
        mode: PermissionMode,
    ) -> MCPPolicyDecision:
        server_identity = MCPServerIdentity(
            identity.server, identity.server_fingerprint
        )
        if self.server_trust_state(server_identity) != "allow":
            return MCPPolicyDecision("deny", "MCP server is not trusted")

        server_config = self.config.servers.get(identity.server)
        tool_config = (
            server_config.tools.get(identity.tool) if server_config is not None else None
        )
        approval: MCPApproval = (
            tool_config.approval
            if tool_config is not None
            else (
                server_config.default_approval
                if server_config is not None
                else self.config.default_approval
            )
        )
        effect: MCPEffect = tool_config.effect if tool_config is not None else "unknown"

        if approval == "forbidden":
            return MCPPolicyDecision("deny", "MCP tool is forbidden by policy")

        if mode is PermissionMode.BYPASS:
            return MCPPolicyDecision("allow", "bypassPermissions allows trusted MCP tool")

        if approval == "deny":
            return MCPPolicyDecision("deny", "MCP tool is denied by policy")

        persisted = identity in self._session_allowed or identity in self.rule_store.load_allowed()

        if mode is PermissionMode.CUSTOM:
            if persisted or approval == "allow":
                return MCPPolicyDecision(
                    "allow", "MCP tool has explicit approval", persistence_allowed=True
                )
            return MCPPolicyDecision(
                "ask", "custom mode requires confirmation", persistence_allowed=True
            )

        if mode is PermissionMode.PLAN:
            if effect == "read" and (approval in {"allow", "auto", "writes"} or persisted):
                return MCPPolicyDecision("allow", "Plan allows explicitly read-only MCP tool")
            return MCPPolicyDecision("deny", "Plan denies MCP tool not explicitly classified read-only")

        if mode is PermissionMode.DONT_ASK:
            if persisted or approval == "allow":
                return MCPPolicyDecision("allow", "MCP tool has explicit approval")
            if effect == "read" and approval in {"auto", "writes"}:
                return MCPPolicyDecision("allow", "MCP tool is explicitly classified read-only")
            return MCPPolicyDecision("deny", "dontAsk denies MCP tool without explicit safe approval")

        if persisted or approval == "allow":
            return MCPPolicyDecision(
                "allow", "MCP tool has explicit approval", persistence_allowed=True
            )
        if approval == "prompt":
            return MCPPolicyDecision(
                "ask", "MCP policy requires confirmation", persistence_allowed=True
            )
        if approval == "writes":
            if effect == "read" or (
                effect == "unknown"
                and hints.read_only is True
                and hints.destructive is not True
            ):
                return MCPPolicyDecision("allow", "MCP read-only hint accepted by writes policy")
            return MCPPolicyDecision(
                "ask", "MCP tool may modify an external service", persistence_allowed=True
            )
        if approval == "auto":
            if effect == "read" or (
                effect == "unknown"
                and hints.read_only is True
                and hints.destructive is not True
            ):
                return MCPPolicyDecision("allow", "MCP tool appears read-only")
            return MCPPolicyDecision(
                "ask", "MCP tool effect is not proven read-only", persistence_allowed=True
            )
        return MCPPolicyDecision("ask", "MCP tool requires confirmation", True)
