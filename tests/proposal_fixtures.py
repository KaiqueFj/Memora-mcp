"""Shared synthetic checkpoint fixtures for owner workflow tests."""

import codecs
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from brain import proposals as p
from brain.vault import Vault

ROOT = Path(__file__).resolve().parents[1]
PATH = "Projects/Farol/Current-State.md"
OLD = """---
schema: memora-checkpoint/v1
type: checkpoint
project: Farol
status: current
timestamp: 2026-01-01T00:00:00Z
---
# Dock
Next: compare fixtures.
"""
BODY = "# Farol\nDecision: keep a copy.  \nNext: testar MAR-702."
# The child simulates only the human terminal and a process exit at the specified
# boundary. It uses the production CLI, locks, SQLite inbox and filesystem.
CHILD = """
import os, sys
from brain import proposals
from unittest.mock import patch
point = sys.argv.pop()
replace = os.replace
def crash(src, dst):
    if point == 'after':
        replace(src, dst)
    os._exit(43)
if point:
    os.replace = crash
with patch.object(sys.stdin, 'isatty', return_value=True), patch.object(sys.stdout, 'isatty', return_value=True):
    proposals.main()
"""


async def retrieve(vault, cache):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=sys.executable,
        args=["-B", str(ROOT / "server.py")],
        env={"BRAIN_VAULT": str(vault), "LOCALAPPDATA": str(cache)},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            assert {t.name for t in tools} == {
                "read_note",
                "list_notes",
                "get_project_context",
                "search_notes",
            }
            assert all(t.annotations.readOnlyHint for t in tools)
            context = await session.call_tool("get_project_context", {"project": "Farol"})
            hit = json.loads(context.content[0].text)["results"][0]
            assert hit["checkpoint_utc"] and hit["path"] == PATH
            note = await session.call_tool("read_note", {"path": PATH})
            source = json.loads(note.content[0].text)
            assert source["version"] == hit["version"]
            return source, hit


class ProposalCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home)))
        self.root = self.home / "vault"
        self.file = self.root / PATH
        self.file.parent.mkdir(parents=True)
        self.original = codecs.BOM_UTF8 + OLD.replace("\n", "\r\n").encode()
        self.file.write_bytes(self.original)
        self.vault = Vault(self.root)
        self.data = dict(
            vault_id=self.vault.vault_id,
            path=PATH,
            project="Farol",
            version=self.vault.read(PATH)["version"],
            timestamp="2026-01-02T00:00:00Z",
            summary="Fictional dock review #702",
            body=BODY,
        )

    def submit(self, **changes):
        data = self.data | changes
        return p.submit(self.vault, data["project"], data["path"], json.dumps(data).encode())[
            "digest"
        ]

    def cli(self, *args, raw=b""):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "brain.proposals", "--vault", str(self.root), *args],
            cwd=ROOT,
            input=raw,
            capture_output=True,
            check=True,
            timeout=15,
        )
        return json.loads(result.stdout.splitlines()[-1])

    def decide(self, digest, action=None):
        with (
            patch.object(sys.stdin, "isatty", return_value=True),
            patch("sys.stdout", new_callable=io.StringIO) as out,
            patch.object(out, "isatty", return_value=True),
            patch("builtins.input", side_effect=action or (lambda _: "approve " + digest)),
        ):
            return p.review(self.vault, digest)

    def child(self, digest, point=""):
        child = subprocess.Popen(
            [sys.executable, "-B", "-c", CHILD, "--vault", str(self.root), "review", digest, point],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(child.__exit__, None, None, None)
        while True:
            line = child.stdout.readline()
            if line.startswith(b"Digest "):
                break
            self.assertTrue(line, "Child failed before review")
        return child
