"""Exercise the actual MCP stdio protocol, not just the underlying functions."""

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from contextlib import chdir
from importlib.metadata import distribution
from importlib.util import find_spec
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


def command(name):
    return str(Path(sysconfig.get_path("scripts")) / (name + (".exe" if os.name == "nt" else "")))


def installed_checks(env):
    package = distribution("memora-mcp")
    demo = package.locate_file("brain/demo")
    vault = Path.cwd() / "fictional vault"
    shutil.copytree(demo, vault)

    def cli(name, *args, raw=b"", error=None, **settings):
        result = subprocess.run(
            [command(name), *args], input=raw, capture_output=True, env=env | settings, timeout=45
        )
        if error:
            assert (
                result.returncode and error in result.stderr and b"Traceback" not in result.stderr
            )
            return
        result.check_returncode()
        return result.stdout.strip().splitlines()[-1].decode()

    assert cli("memora-mcp", "--version") == package.version
    cli("memora-mcp", "status", BRAIN_VAULT="", error=b"BRAIN_VAULT")
    cli("memora-mcp", "status", BRAIN_VAULT=".", error=b"BRAIN_VAULT")
    cli("memora-mcp", MEMORA_E5_DIR=str(vault), error=b"Missing or unverified E5")
    if find_spec("pypdf") is None:
        cli(
            "memora-mcp",
            "status",
            MEMORA_DOCUMENTS='["01-Projects/Demo/sample.pdf"]',
            error=b"PDF support requires",
        )
    cli("memora-mcp", "status", MEMORA_DOCUMENTS="[", error=b"MEMORA_DOCUMENTS")
    cli("memora-mcp", "status", BRAIN_VAULT=str(vault / "missing"), error=b"BRAIN_VAULT")
    selected = ["--vault", str(vault)]
    handoff = json.loads(cli("memora-handoff", "AtendeFlow", *selected))
    assert handoff["path"] == "01-Projects/AtendeFlow/Current-State.md"
    assert (handoff["start_line"], handoff["end_line"]) == (1, 16)
    target = vault / handoff["path"]
    original = target.read_bytes()
    assert handoff["version"] == hashlib.sha256(original).hexdigest()
    data = dict(
        vault_id=hashlib.sha256(str(vault.resolve()).encode()).hexdigest(),
        project="AtendeFlow",
        path=handoff["path"],
        version=handoff["version"],
        timestamp="2026-12-30T00:19:11Z",
        summary="Fictional install test",
        body="# Check installation\nReview the offline installation.",
    )
    pending = json.loads(
        cli(
            "memora-proposals",
            *selected,
            "import",
            data["project"],
            data["path"],
            raw=json.dumps(data).encode(),
        )
    )
    digest = pending["digest"]
    assert pending["state"] == "pending"
    review = cli(
        "memora-proposals", *selected, "review", digest, raw=f"approve {digest}\n".encode()
    )
    assert json.loads(review) == pending and target.read_bytes() == original
    print("Installed version, invalid configuration, checkpoint and non-interactive refusal PASS")


async def run(cache, installed=False):
    env = dict(os.environ, LOCALAPPDATA=cache, USERPROFILE=cache, HOME=cache)
    for key in ("BRAIN_VAULT", "MEMORA_DOCUMENTS", "MEMORA_E5_DIR", "PYTHONPATH", "PYTHONHOME"):
        env.pop(key, None)
    if installed:
        installed_checks(env)
        params = StdioServerParameters(command=command("memora-mcp"), env=env)
    else:
        env["BRAIN_VAULT"] = str(ROOT / "demo-vault")
        params = StdioServerParameters(
            command=sys.executable, args=[str(ROOT / "server.py")], env=env
        )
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
    parser = argparse.ArgumentParser()
    parser.add_argument("--installed", action="store_true")
    with tempfile.TemporaryDirectory() as directory, chdir(directory):
        asyncio.run(run(directory, parser.parse_args().installed))
