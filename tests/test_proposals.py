"""Synthetic owner-terminal and independent MCP retrieval proofs."""

import asyncio
import codecs
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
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


class Proposals(unittest.TestCase):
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

    def test_owner_and_fresh_mcp(self):
        source, _ = asyncio.run(retrieve(self.root, self.home))
        self.data["version"] = source["version"]
        pending = self.cli("import", "Farol", PATH, raw=json.dumps(self.data).encode())
        digest = pending["digest"]
        self.assertEqual(self.submit(), digest)
        self.assertEqual(self.cli("pending"), [dict(digest=digest, state="pending")])
        self.assertEqual(self.file.read_bytes(), self.original)
        self.assertEqual(self.cli("review", digest, raw=f"approve {digest}\n".encode()), pending)
        self.assertEqual(self.file.read_bytes(), self.original)
        mode = stat.S_IMODE(self.file.stat().st_mode)
        receipt = self.decide(digest)
        self.assertEqual(receipt["state"], "applied")
        expected = (
            self.original.split(b"# Dock")[0].replace(b"01-01T", b"01-02T")
            + BODY.replace("\n", "\r\n").encode()
            + b"\r\n"
        )
        self.assertEqual(self.file.read_bytes(), expected)
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), mode)
        self.assertEqual(self.cli("review", digest), receipt)
        note, hit = asyncio.run(retrieve(self.root, self.home))
        self.assertEqual(note["version"], hashlib.sha256(expected).hexdigest())
        self.assertEqual(
            (note["path"], hit["start_line"], hit["end_line"], hit["excerpt"]), (PATH, 8, 10, BODY)
        )
        self.assertEqual(note["text"].splitlines()[7:], BODY.splitlines())

    def test_confirmation_rejection_and_exact_diff(self):
        digest = self.submit(summary='Á \\n "review"')
        with redirect_stdout(io.StringIO()) as out:
            p.review(self.vault, digest)
        rendered = out.getvalue()
        self.assertTrue(rendered.isascii())
        self.assertIn(r"\ufeff---\r\n", rendered)
        self.assertIn(r"copy.  \r\n", rendered)
        self.assertIn(digest, rendered)
        for choice in ("", "yes", "approve " + "0" * 64, "approve " + digest + " "):
            self.assertEqual(self.decide(digest, lambda _: choice)["state"], "pending")
        rejected = self.decide(digest, lambda _: "reject")
        self.assertEqual(rejected["state"], "rejected")
        self.assertEqual(self.cli("review", digest), rejected)
        self.assertEqual(self.decide(self.submit(summary='Á \\n "review"')), rejected)
        self.assertEqual(self.file.read_bytes(), self.original)

    def test_edit_and_inbox_tampering_during_review(self):
        digest = self.submit()

        def edit(_):
            self.file.write_bytes(self.original + b"external edit")
            return "approve " + digest

        with self.assertRaisesRegex(ValueError, "Conflict"):
            self.decide(digest, edit)
        self.assertEqual(self.file.read_bytes(), self.original + b"external edit")
        self.file.write_bytes(self.original)

        def change(_):
            with p.inbox(self.vault) as db, db:
                db.execute(
                    "UPDATE proposals SET request=?",
                    (json.dumps(self.data | {"summary": "changed"}).encode(),),
                )
            return "approve " + digest

        with self.assertRaisesRegex(ValueError, "integrity"):
            self.decide(digest, change)
        self.assertEqual(self.file.read_bytes(), self.original)

    def test_tampered_stage_never_replaces_source(self):
        digest = self.submit()
        check = p.check

        def interfere(*args):
            result = check(*args)
            for temp in self.file.parent.glob(".memora-*.tmp"):
                temp.write_bytes(b"changed")
            return result

        with patch.object(p, "check", interfere), self.assertRaises(ValueError):
            self.decide(digest)
        self.assertEqual(self.file.read_bytes(), self.original)
        self.assertEqual(self.cli("pending"), [dict(digest=digest, state="writing")])
        (temp,) = self.file.parent.glob(".memora-*.tmp")
        self.assertEqual(temp.read_bytes(), b"changed")
        temp.unlink()
        self.assertEqual(self.cli("review", digest)["state"], "interrupted")

    def test_lf_no_final_newline_and_mode(self):
        raw = OLD.rstrip().encode()
        self.file.write_bytes(raw)
        self.file.chmod(0o640)
        try:
            mode = stat.S_IMODE(self.file.stat().st_mode)
            digest = self.submit(version=p.sha(raw))
            self.assertEqual(self.decide(digest)["state"], "applied")
            self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), mode)
            self.assertEqual(
                self.file.read_bytes(),
                raw.split(b"# Dock")[0].replace(b"01-01T", b"01-02T") + BODY.encode(),
            )
        finally:
            self.file.chmod(0o600)

    def test_racing_reviewers(self):
        digest = self.submit()
        children = [self.child(digest) for _ in range(2)]
        for child in children:
            child.stdin.write(f"approve {digest}\n".encode())
            child.stdin.flush()
        receipts = []
        for child in children:
            output, err = child.communicate(timeout=20)
            self.assertEqual(child.returncode, 0, err)
            receipts.append(json.loads(output[output.index(b"{") :]))
        self.assertEqual(receipts[0], receipts[1])
        self.assertEqual(receipts[0]["state"], "applied")
        self.file.write_bytes(self.original)
        self.assertEqual(self.decide(digest), receipts[0])
        self.assertEqual(self.file.read_bytes(), self.original)

    def test_process_exit_before_and_after_replace(self):
        for point, result in (("before", "interrupted"), ("after", "recovered")):
            digest = self.submit(summary=point)
            child = self.child(digest, point)
            child.communicate(f"approve {digest}\n".encode(), timeout=20)
            self.assertEqual(child.returncode, 43)
            current = self.file.read_bytes()
            self.assertEqual(current == self.original, point == "before")
            self.assertEqual(self.cli("pending"), [dict(digest=digest, state="writing")])
            receipt = self.cli("review", digest)
            self.assertEqual(receipt["state"], result)
            self.assertEqual(self.decide(digest), receipt)
            self.assertEqual(self.file.read_bytes(), current)
            self.assertEqual(list(self.file.parent.iterdir()), [self.file])

    def test_invalid_data_and_selection(self):
        for change in (
            {"path": "Projects/Private/Current-State.md", "project": "Private"},
            {"project": "Other"},
            {"path": "Projects/Farol/../Current-State.md"},
            {"path": PATH.lower()},
            {"path": PATH.replace("Current-State", "Secrets")},
            {"vault_id": "0" * 64},
            {"version": "0" * 64},
            {"body": "# Empty\n"},
            {"body": "# Title\ntext\x1b[2J"},
            {"summary": "abc\u202etest"},
            {"timestamp": "2026-01-01T00:00:00Z"},
            {"extra": True},
            {"summary": []},
            {"body": "# Big\n" + "a" * 12000},
            {"body": "# Big\n" + "a" * 65536},
        ):
            with self.subTest(field=list(change)), self.assertRaises(ValueError):
                self.submit(**change)
        raw = json.dumps(self.data).encode()
        for bad in (b"{}", b"\xff", b'{"body":"duplicate",' + raw[1:], b"[" * 2000):
            with self.assertRaises(ValueError):
                p.submit(self.vault, "Farol", PATH, bad)
        with self.assertRaises(ValueError):
            p.submit(self.vault, "Other", PATH, raw)
        self.assertEqual(self.file.read_bytes(), self.original)
        for old in ("type: checkpoint", "status: current", "project: Farol"):
            raw = self.original.replace(old.encode(), b"kind: note")
            self.file.write_bytes(raw)
            with self.assertRaises(ValueError):
                self.submit(version=p.sha(raw))

    def test_competing_checkpoint_and_readonly(self):
        digest = self.submit()
        other = self.root / "01-Projects/farol/Other.md"
        other.parent.mkdir(parents=True)
        other.write_bytes(self.original.replace(b"Farol", b"farol"))
        with self.assertRaisesRegex(ValueError, "Competing"):
            self.decide(digest)
        other.unlink()
        self.file.chmod(0o400)
        try:
            with self.assertRaisesRegex(ValueError, "Read-only"):
                self.decide(digest)
        finally:
            self.file.chmod(0o600)
        self.assertEqual(self.file.read_bytes(), self.original)

    def test_links_and_hidden(self):
        digest = self.submit()
        outside = self.home / "outside"
        self.file.parent.rename(outside)
        if os.name == "nt":
            subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(self.file.parent), str(outside)],
                capture_output=True,
                check=True,
            )
        else:
            self.file.parent.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.decide(digest)
        if os.name == "nt":
            self.file.parent.rmdir()
        else:
            self.file.parent.unlink()
        outside.rename(self.file.parent)
        if os.name != "nt":
            self.file.rename(outside)
            self.file.symlink_to(outside)
            with self.assertRaises(ValueError):
                self.decide(digest)
            self.file.unlink()
            outside.rename(self.file)
        if os.name == "nt":
            for path in (self.file, self.file.parent):
                subprocess.run(["attrib", "+H", str(path)], check=True)
                try:
                    with self.assertRaises(ValueError):
                        self.decide(digest)
                finally:
                    subprocess.run(["attrib", "-H", str(path)], check=True)
        os.link(self.file, outside)
        with self.assertRaises(ValueError):
            self.decide(digest)
        self.assertEqual(outside.read_bytes(), self.original)
        self.assertEqual(self.file.read_bytes(), self.original)
