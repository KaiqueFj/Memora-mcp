import tempfile
import unittest
from pathlib import Path

from brain.vault import Vault


class VaultTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "Projects").mkdir()
        (self.root / "Projects" / "Decision.md").write_text(
            "# Decision\nConfirmação idempotente.\n", encoding="utf-8"
        )
        (self.root / "Other.md").write_text("Idempotente em outro contexto.", encoding="utf-8")
        (self.root / ".obsidian").mkdir()
        (self.root / ".obsidian" / "hidden.md").write_text("hidden keyword", encoding="utf-8")
        (self.root / "private").mkdir()
        (self.root / "private" / "secret.md").write_text("hidden keyword", encoding="utf-8")
        (self.root / "secret.txt").write_text("not Markdown", encoding="utf-8")
        self.vault = Vault(self.root)
        cache = tempfile.TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        self.vault.index = Path(cache.name) / "test.db"

    def test_list_excludes_private_and_non_markdown(self):
        self.assertEqual(self.vault.paths(), ["Other.md", "Projects/Decision.md"])

    def test_search_matches_accent_and_returns_source(self):
        hit = self.vault.search("confirmacao")["results"][0]
        self.assertEqual(hit["path"], "Projects/Decision.md")
        self.assertEqual(hit["start_line"], 1)
        self.assertEqual(hit["end_line"], 2)

    def test_folder_scope(self):
        self.assertEqual(
            [r["path"] for r in self.vault.search("idempotente", folder="Projects")["results"]],
            ["Projects/Decision.md"],
        )

    def test_read_returns_lines_and_hash(self):
        r = self.vault.read("Projects/Decision.md", 2, 1)
        self.assertEqual(r["text"], "Confirmação idempotente.")
        self.assertEqual(len(r["version"]), 64)

    def test_change_visible_without_restart(self):
        p = self.root / "Projects" / "Decision.md"
        p.write_text("fresh orchid", encoding="utf-8")
        self.assertFalse(self.vault.search("confirmacao")["results"])
        self.assertEqual(self.vault.search("orchid")["results"][0]["path"], "Projects/Decision.md")

    def test_delete_disappears(self):
        (self.root / "Projects" / "Decision.md").unlink()
        self.assertFalse(self.vault.search("confirmacao")["results"])

    def test_traversal_and_private_rejected(self):
        for path in (
            "../secret.md",
            "Projects/../Other.md",
            "C:/secret.md",
            "/Other.md",
            "Projects\\Decision.md",
            ".obsidian/hidden.md",
            "private/secret.md",
            "secret.txt",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.vault.read(path)

    def test_query_with_fts_operators(self):
        self.assertIsInstance(self.vault.search('confirmacao" OR *')["results"], list)


if __name__ == "__main__":
    unittest.main()
