"""MCP gateway stand-in (D-095): the registry of external MCP connections.

In production this role is a bought product (Unity Gateway MCP services, LiteLLM MCP gateway, ...)
holding connections, secrets, tool allow-lists and rate limits. Here it is a YAML file plus ~60 lines:

* each entry: transport/target, a credential *reference* (env var NAME, never a value), an allow-list;
* only the KB gateway's service principals may call through it (`PRINCIPALS`); agents have no path to it;
* a tool outside the allow-list is denied and written to the audit log;
* rate limits are design-only: not enforced here.
"""

from __future__ import annotations

import importlib
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from kb.db import session
from kb.gateway import audit
from kb.gateway.policy import Caller

CONNECTIONS_PATH = Path(os.getenv("KB_CONNECTIONS_FILE", Path(__file__).with_name("connections.yaml")))
# The only service principals with a grant on the registry: both are parts of the KB gateway.
# Agents never hold one, so they cannot reach a vendor server except through a gateway tool.
PRINCIPALS = ("action-gateway", "kb-gateway-read")   # writes + verify-then-act reads / agents' live reads


class ConnectionDenied(RuntimeError):
    def __init__(self, rule: str):
        super().__init__(rule)
        self.rule = rule


@dataclass(frozen=True)
class Connection:
    name: str
    transport: str
    target: str
    credential_ref: str
    owner: str
    allowed_tools: tuple[str, ...] = field(default_factory=tuple)

    def credential(self) -> str | None:
        """Resolve the secret from the environment at call time. Never log or display the result."""
        return os.environ.get(self.credential_ref) if self.credential_ref else None

    def public(self) -> dict:
        """What the UI may show: the reference name and whether it is set, never the value."""
        return {"name": self.name, "transport": self.transport, "target": self.target,
                "credential_ref": self.credential_ref, "credential_set": self.credential() is not None,
                "owner": self.owner, "allowed_tools": list(self.allowed_tools)}


class ConnectionRegistry:
    def __init__(self, path: Path | None = None):
        raw = yaml.safe_load(Path(path or CONNECTIONS_PATH).read_text()) or {}
        self.connections = {
            name: Connection(name, c.get("transport", "in-memory"), c.get("target", ""), c.get("credential_ref", ""),
                             c.get("owner", ""), tuple(c.get("allowed_tools", [])))
            for name, c in raw.get("servers", {}).items()}

    def authorize(self, caller: Caller, principal: str, server: str, tool: str) -> Connection:
        """Gate every external call. Denials are audited (event `mcp_gateway`)."""
        conn_ = self.connections.get(server)
        rule = (f"mcp_gateway: principal {principal} has no grant" if principal not in PRINCIPALS
                else f"mcp_gateway: unknown server {server}" if conn_ is None
                else f"mcp_gateway: tool {tool} not in allow-list of {server}" if tool not in conn_.allowed_tools
                else None)
        with session() as db:
            audit.log(db, caller, "mcp_gateway", tool, "deny" if rule else "allow",
                      rule or f"allow-list of {server} grants {tool}",
                      {"server": server, "principal": principal, "credential_ref": conn_.credential_ref if conn_ else None})
        if rule:
            raise ConnectionDenied(rule)
        return conn_

    def server_object(self, conn_: Connection):
        """The FastMCP server (in-memory) or URL for the connection. A real credential would be passed
        as the client's auth here, resolved from `credential_ref` and never stored."""
        if conn_.transport == "in-memory":
            module, attr = conn_.target.split(":")
            return getattr(importlib.import_module(module), attr)
        return conn_.target  # http(s) URL: FastMCP's Client infers the transport


_registry: ConnectionRegistry | None = None


def registry() -> ConnectionRegistry:
    global _registry
    if _registry is None:
        _registry = ConnectionRegistry()
    return _registry
