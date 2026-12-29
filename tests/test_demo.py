import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from brain.vault import Vault
from demo import ROOT, play


class PlaygroundTest(unittest.TestCase):
    def test_guided_session(self):
        vault = Vault(ROOT / "demo-vault")
        output = io.StringIO()
        commands = "!!!\nunmatchedxyz\nobservability\n/checkpoint\n/quit\nreplay\n"
        with (
            tempfile.TemporaryDirectory() as temp,
            redirect_stdout(output),
            patch("sys.stdin", io.StringIO(commands)),
        ):
            vault.index = Path(temp) / "demo.sqlite3"
            play(vault)
        text = output.getvalue()
        self.assertIn("reject it as stale", text)
        self.assertIn("Decisions.md (lines 5-11)", text)
        self.assertIn("Provide at least one search term", text)
        self.assertIn("No matches", text)
        self.assertIn("Log the operation identifier", text)
        self.assertIn("Current-State.md (lines 1-16)", text)
        self.assertIn("Next", text)
        self.assertEqual(text.count("> "), 5)
