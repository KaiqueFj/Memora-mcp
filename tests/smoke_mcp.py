"""Exercise the actual MCP stdio protocol, not just the underlying functions."""
from pathlib import Path
import asyncio
import json
import sys
import os
import tempfile
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]


def payload(result):
    assert not result.isError, result
    if result.structuredContent is not None:
        return result.structuredContent
    return json.loads(result.content[0].text)


async def run(cache):
    env = dict(os.environ, BRAIN_VAULT=str(ROOT / "demo-vault"), LOCALAPPDATA=cache)
    params = StdioServerParameters(command=sys.executable,
                                   args=[str(ROOT / "server.py")], env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            assert {t.name for t in tools.tools} == {"list_notes", "search_notes", "read_note", "get_project_context"}
            print("MCP initialized; exactly four read-only tools discovered")
            assert all(t.annotations.readOnlyHint for t in tools.tools)
            context = payload(await session.call_tool("get_project_context", {"project":"AtendeFlow"}))
            assert len(context["results"]) == 2 and "AMBER-ORCHID-731" in str(context), context
            hit = context["results"][0]
            assert hit["path"] == "01-Projects/AtendeFlow/Current-State.md" and hit["checkpoint_utc"]
            checkpoint = payload(await session.call_tool("read_note", {"path": hit["path"]}))
            assert checkpoint["version"] == hit["version"]
            assert "15 Memora tests" in checkpoint["text"] and "remains unverified" in checkpoint["text"]
            assert "AMBER-ORCHID-731" in context["results"][1]["excerpt"]
            listing = payload(await session.call_tool("list_notes", {"folder": "01-Projects/AtendeFlow"}))
            assert listing["total"] == 2, listing
            result = payload(await session.call_tool("search_notes", {"query": "stale confirmation", "folder": "01-Projects/AtendeFlow"}))
            assert result["results"], result
            note = payload(await session.call_tool("read_note", {"path": "01-Projects/AtendeFlow/Decisions.md"}))
            assert "AMBER-ORCHID-731" in note["text"], note
            print("Search/read proof: AMBER-ORCHID-731 from " + note["path"])
            rejected = await session.call_tool("read_note", {"path": "../requirements.txt"})
            assert rejected.isError, rejected
            print("Traversal rejected; MCP smoke test PASS")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(run(directory))
