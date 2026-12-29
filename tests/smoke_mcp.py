"""Exercise the actual MCP stdio protocol, not just the underlying functions."""

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]


def payload(result):
    assert not result.isError, result
    # Some clients expose only MCP text blocks to the model.
    assert len(result.content) == 1 and result.content[0].type == "text"
    data = json.loads(result.content[0].text)
    if result.structuredContent is not None:
        assert result.structuredContent == data
    return data


async def run(cache):
    env = dict(os.environ, BRAIN_VAULT=str(ROOT / "demo-vault"), LOCALAPPDATA=cache)
    params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "server.py")], env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            required = {
                "list_notes": [],
                "search_notes": ["query"],
                "read_note": ["path"],
                "get_project_context": ["project"],
            }
            assert sorted(t.name for t in tools.tools) == sorted(required)
            for tool in tools.tools:
                assert tool.inputSchema["type"] == "object"
                assert tool.inputSchema.get("required", []) == required[tool.name]
                assert tool.annotations.readOnlyHint and tool.annotations.destructiveHint is False
            print("MCP initialized; four read-only tool schemas verified")
            context = payload(
                await session.call_tool("get_project_context", {"project": "AtendeFlow"})
            )
            assert len(context["results"]) == 2 and "AMBER-ORCHID-731" in str(context), context
            hit = context["results"][0]
            assert (
                hit["path"] == "01-Projects/AtendeFlow/Current-State.md" and hit["checkpoint_utc"]
            )
            checkpoint = payload(await session.call_tool("read_note", {"path": hit["path"]}))
            assert checkpoint["version"] == hit["version"]
            assert (
                "15 Memora tests" in checkpoint["text"]
                and "remains unverified" in checkpoint["text"]
            )
            assert "AMBER-ORCHID-731" in context["results"][1]["excerpt"]
            listing = payload(
                await session.call_tool("list_notes", {"folder": "01-Projects/AtendeFlow"})
            )
            assert listing["total"] == 2, listing
            result = payload(
                await session.call_tool(
                    "search_notes",
                    {"query": "stale confirmation", "folder": "01-Projects/AtendeFlow"},
                )
            )
            decision = result["results"][0]
            assert decision["path"] == "01-Projects/AtendeFlow/Decisions.md"
            note = payload(
                await session.call_tool(
                    "read_note",
                    {
                        "path": decision["path"],
                        "start_line": 8,
                        "line_count": 4,
                    },
                )
            )
            assert note["path"] == decision["path"] and note["version"] == decision["version"]
            assert (note["start_line"], note["end_line"]) == (8, 11)
            assert "reject it as stale" in note["text"] and "AMBER-ORCHID-731" in note["text"], note
            print("Search/read proof: AMBER-ORCHID-731 from " + note["path"] + " lines 8-11")
            rejected = await session.call_tool("read_note", {"path": "../requirements.txt"})
            assert rejected.isError, rejected
            print("Traversal rejected; MCP smoke test PASS")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(run(directory))
