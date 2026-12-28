import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from brain.vault import Vault, MAX_FILE_BYTES


class IndexTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name) / "vault"
        root.mkdir()
        self.v = Vault(root)
        self.v.index = root.parent / "test.db"
        self.p = root / "One.md"

    def test_lifecycle(self):
        self.assertEqual(self.v.status()["notes"], 0)
        self.p.write_bytes(b"first")
        self.assertEqual(self.v.status()["updated"], 1)
        before = self.p.stat()
        self.p.write_bytes(b"later")
        os.utime(self.p, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertFalse(self.v.search("first")["results"])
        self.p.rename(self.p.with_name("Two.md"))
        self.assertEqual([r["path"] for r in self.v.search("later")["results"]], ["Two.md"])
        self.assertEqual(self.v.status()["updated"], 0)
        self.assertEqual(self.v.status(True)["chunks"], 1)
        self.p.with_name("Two.md").unlink()
        self.assertEqual(self.v.status()["chunks"], 0)

    def test_metadata(self):
        self.p.write_text("---\nproject: Demo\ntags: [Tech, data]\ntype: ADR\n---\n"
                          "# First\nEnglish\n## Escolha\nConfirmação #api [[Target|link]]", encoding="utf8")
        hit, = self.v.search("confirmacao", project="demo", tag="tech", note_type="adr")["results"]
        self.assertEqual((hit["heading"], hit["start_line"], hit["end_line"]), ("Escolha", 8, 9))
        self.assertEqual(hit["links"], ["Target"])
        self.assertIn("api", hit["tags"])
        self.assertFalse(self.v.context("other")["results"])
        self.assertEqual(self.v.search("English")["results"][0]["end_line"], 7)

    def test_concurrent(self):
        self.p.write_bytes(b"# A\nword\n# B\nword")
        with ThreadPoolExecutor(4) as pool:
            pages = list(pool.map(lambda i: self.v.search("word", 1, offset=i%2), range(8)))
        self.assertEqual([p["results"][0]["heading"] for p in pages], ["A","B"]*4)

    def test_rollback(self):
        self.p.write_bytes(b"old")
        self.v.status()
        self.p.write_bytes(b"new")
        with patch("brain.index.parse", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.v.status(True)
        db = sqlite3.connect(self.v.index)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT body FROM chunks").fetchone(), ("old",))
        self.assertTrue(self.v.search("new")["results"])

    def test_bad_inputs(self):
        self.p.write_bytes(b"---\ntags: [\n---\nrecover")
        self.assertTrue(self.v.search("recover")["results"])
        for raw in (b"\xff", b"x"*(MAX_FILE_BYTES+1)):
            self.p.write_bytes(raw)
            self.assertEqual(self.v.status()["notes"], 0)
        self.v.index = self.v.root / "bad.db"
        with self.assertRaises(ValueError):
            self.v.status()
        self.assertFalse(self.v.index.exists())

    def test_link(self):
        target = self.p.parent.parent / "outside.md"
        target.write_bytes(b"outside")
        os.link(target, self.p)
        self.assertFalse(self.v.search("outside")["results"])
        with self.assertRaises(ValueError):
            self.v.read("One.md")

    @unittest.skipUnless(os.name == "nt", "Windows junction")
    def test_junction(self):
        import subprocess
        outside = self.v.root.parent / "outside"
        outside.mkdir()
        (outside / "hidden.md").write_bytes(b"hidden")
        link = self.v.root / "escape"
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                       check=True, capture_output=True)
        self.assertEqual(self.v.paths(), [])
        with self.assertRaises(ValueError):
            self.v.read("escape/hidden.md")
