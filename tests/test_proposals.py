"""Synthetic owner-terminal and independent MCP retrieval proofs."""

import asyncio
import hashlib
import io
import json
import os
import sqlite3
import stat
import subprocess
from contextlib import closing, redirect_stdout
from unittest.mock import patch

from brain import proposals as p
from tests.proposal_fixtures import BODY, OLD, PATH, ProposalCase, retrieve


class Proposals(ProposalCase):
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

    def test_retention_and_replay(self):
        with patch.object(p, "now", return_value="2026-01-01T00:00:00.000000+00:00"):
            old = self.submit(summary="old")
            rejected = self.decide(self.submit(summary="no"), lambda _: "reject")
            applied = self.decide(self.submit())
        self.file.write_bytes(self.original)
        with patch.object(p, "now", return_value="2026-01-31T00:00:00.000000+00:00"):
            with self.assertRaises(ValueError):
                self.decide(old)
            with p.inbox(self.vault) as db:
                batch = p.cleanup_batch(db)
            self.assertEqual(
                batch,
                [
                    (old, "pending"),
                    (rejected["digest"], "rejected"),
                    (applied["digest"], "applied"),
                ],
            )
            with self.assertRaises(ValueError):
                p.cleanup(self.vault, batch[:-1])
            p.cleanup(self.vault, batch)
        with p.inbox(self.vault) as db:
            self.assertEqual(p.cleanup_batch(db), [])
            self.assertEqual(
                db.execute(
                    "SELECT count(*),count(original),count(request) FROM proposals"
                ).fetchone(),
                (3, 0, 0),
            )
        for summary, outcome in (
            ("old", "expired"),
            ("no", "rejected"),
            (self.data["summary"], "applied"),
        ):
            digest = self.submit(summary=summary)
            self.assertEqual(self.cli("review", digest)["state"], outcome)
            self.assertEqual(
                p.decide(self.vault, digest, self.data["version"], "approve")["state"], outcome
            )
        self.assertEqual(self.cli("review", applied["digest"]), applied)
        self.assertEqual(self.cli("review", rejected["digest"]), rejected)
        self.assertEqual(self.file.read_bytes(), self.original)

    def test_legacy_inbox_and_interrupted_recovery(self):
        pending = self.submit()
        writing = self.submit(summary="crash")
        child = self.child(writing, "before")
        child.communicate(f"approve {writing}\n".encode(), timeout=20)
        self.assertEqual(child.returncode, 43)
        rejected = self.decide(self.submit(summary="declined"), lambda _: "reject")
        file = self.home / ".memora-approvals" / (self.vault.vault_id + ".sqlite3")
        with closing(sqlite3.connect(file)) as db, db:
            db.execute("ALTER TABLE proposals DROP COLUMN created")
        with p.inbox(self.vault) as db:
            self.assertEqual(p.cleanup_batch(db), [])
            self.assertTrue(p.fresh(db, pending))
        with patch.object(p, "now", return_value="2099-01-01T00:00:00.000000+00:00"):
            with p.inbox(self.vault) as db:
                batch = p.cleanup_batch(db)
            self.assertEqual(batch, [(pending, "pending"), (rejected["digest"], "rejected")])
            p.cleanup(self.vault, batch)
        self.assertEqual(self.cli("review", rejected["digest"]), rejected)
        self.assertEqual(self.cli("pending"), [dict(digest=writing, state="writing")])
        with self.assertRaises(ValueError):
            p.decide(self.vault, writing, self.data["version"], "approve")
        self.assertEqual(self.cli("review", writing)["state"], "interrupted")
        self.assertEqual(list(self.file.parent.iterdir()), [self.file])
        self.assertEqual(self.file.read_bytes(), self.original)

    def test_bounded_cleanup_and_review_binding(self):
        with patch.object(p, "now", return_value="2026-01-01T00:00:00.000000+00:00"):
            digests = [self.submit(summary=str(i)) for i in range(51)]
            with self.assertRaisesRegex(ValueError, "stale review"):
                p.decide(self.vault, digests[0], "0" * 64, "approve")
        with patch.object(p, "now", return_value="2026-02-01T00:00:00.000000+00:00"):
            with p.inbox(self.vault) as db:
                batch = p.cleanup_batch(db)
            self.assertEqual(batch, [(d, "pending") for d in digests[:50]])
            self.decide(digests[0], lambda _: "reject")
            with self.assertRaisesRegex(ValueError, "selection changed"):
                p.cleanup(self.vault, batch)
            with p.inbox(self.vault) as db:
                self.assertEqual(p.cleanup_batch(db), [(d, "pending") for d in digests[1:]])
        self.assertEqual(self.file.read_bytes(), self.original)
