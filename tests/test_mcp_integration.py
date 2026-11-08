"""Real MCP SDK integration: the agent must be able to see and pass the key.

Skipped when the ``mcp`` package is not installed. Supports mcp 2.x
(``MCPServer``) and mcp 1.x (``FastMCP``).
"""

import asyncio
import inspect

import pytest

from idemkey import DedupStore, mcp_tool

mcp = pytest.importorskip("mcp")
try:
    from mcp.server.mcpserver import MCPServer as Server
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as Server


def test_key_param_in_signature(tmp_path):
    store = DedupStore(str(tmp_path / "t.db"))

    @mcp_tool(store=store)
    def capture(order_id: str) -> dict:
        return {"order": order_id}

    assert "idemkey" in inspect.signature(capture).parameters
    store.close()


def test_mcp_schema_exposes_key_and_dedups(tmp_path):
    store = DedupStore(str(tmp_path / "t.db"))
    server = Server("orders")
    calls = []

    @server.tool()
    @mcp_tool(store=store)
    def capture(order_id: str) -> dict:
        """Capture payment for an order."""
        calls.append(order_id)
        return {"order": order_id}

    async def run():
        tools = {t.name: t for t in await server.list_tools()}
        tool = tools["capture"]
        schema = getattr(tool, "input_schema", None) or tool.inputSchema
        assert "idemkey" in schema["properties"]
        assert "idemkey" not in schema.get("required", [])
        args = {"order_id": "ord-1", "idemkey": "k-1"}
        await server.call_tool("capture", args)
        await server.call_tool("capture", args)

    asyncio.run(run())
    assert calls == ["ord-1"]
    store.close()


def test_key_arg_name_collision_refused():
    def f(idemkey):
        return idemkey

    with pytest.raises(TypeError, match="already has a parameter"):
        mcp_tool(f)
