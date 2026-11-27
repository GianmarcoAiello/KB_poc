"""Tiny synchronous MCP client helper (our own gateway, plus the registry-gated external path).

The POC runs MCP servers in-process (FastMCP in-memory transport) to keep setup
to zero; the protocol, tool schemas and calls are the same as over HTTP/stdio.
"""

from __future__ import annotations

import asyncio
import concurrent.futures


def _server(name: str):
    if name == "kb":
        from kb.gateway.mcp_server import kb_mcp
        return kb_mcp
    if name.startswith("kb:"):  # "kb:<agent>": the gateway filtered to that agent's scope
        from kb.gateway.mcp_server import build_server
        return build_server(name.split(":", 1)[1])
    raise ValueError(f"unknown server {name!r} (external servers go through call_external_sync)")


async def call_tool(server, tool: str, args: dict):
    """`server` is a name for our own gateway, or a FastMCP server object / URL (external, via the registry)."""
    from fastmcp import Client

    async with Client(_server(server) if isinstance(server, str) else server) as client:
        result = await client.call_tool(tool, args, raise_on_error=False)
        if result.is_error:
            raise RuntimeError(" ".join(getattr(c, "text", "") for c in result.content))
        return result.data if result.data is not None else result.structured_content


async def list_tools(server: str) -> list[str]:
    from fastmcp import Client

    async with Client(_server(server)) as client:
        return [t.name for t in await client.list_tools()]


async def describe_tools(server: str) -> list[dict]:
    """Name, description and parameter names of each tool, as an LLM would be shown them.
    The identity arguments are injected by the runtime, so they are not part of the menu."""
    from fastmcp import Client

    async with Client(_server(server)) as client:
        tools = await client.list_tools()
    return [{"name": t.name, "description": (t.description or "").strip(),
             "params": [p for p in (getattr(t, "input_schema", None) or t.inputSchema).get("properties", {})
                        if p not in ("user", "agent", "run_id")]} for t in tools]


def _run_sync(coro):
    """Run a coroutine from sync code, even when an event loop is already running
    (e.g. the gateway calling the Jira MCP from inside its own MCP tool)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def call_tool_sync(server, tool: str, args: dict):
    return _run_sync(call_tool(server, tool, args))


def describe_tools_sync(server: str) -> list[dict]:
    return _run_sync(describe_tools(server))


def call_external_sync(caller, server: str, tool: str, args: dict, principal: str = "action-gateway"):
    """Call a vendor MCP server through the connection registry (MCP gateway stand-in).
    Denied (and audited) unless `principal` is a KB gateway principal and the tool is on the allow-list."""
    from kb.gateway.connections import registry

    reg = registry()
    conn = reg.authorize(caller, principal, server, tool)
    return call_tool_sync(reg.server_object(conn), tool, args)
