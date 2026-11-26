"""Tiny synchronous MCP client helper.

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
    if name == "jira":
        from kb.gateway.jira_mock_mcp import jira_mcp
        return jira_mcp
    raise ValueError(name)


async def call_tool(server: str, tool: str, args: dict):
    from fastmcp import Client

    async with Client(_server(server)) as client:
        result = await client.call_tool(tool, args, raise_on_error=False)
        if result.is_error:
            raise RuntimeError(" ".join(getattr(c, "text", "") for c in result.content))
        return result.data if result.data is not None else result.structured_content


async def list_tools(server: str) -> list[str]:
    from fastmcp import Client

    async with Client(_server(server)) as client:
        return [t.name for t in await client.list_tools()]


def call_tool_sync(server: str, tool: str, args: dict):
    """Run an MCP call from sync code, even when an event loop is already running
    (e.g. the gateway calling the Jira MCP from inside its own MCP tool)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(call_tool(server, tool, args))
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, call_tool(server, tool, args)).result()
