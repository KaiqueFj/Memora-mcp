"""Synthetic local desktop owner review and recovery proofs."""

import asyncio
import json
import os
import sys
from unittest.mock import patch

from brain import proposals as p
from tests.proposal_fixtures import BODY, PATH, ProposalCase, retrieve


class DesktopOwner(ProposalCase):
    def desktop(self, exercise):
        try:
            import tkinter as tk
        except ImportError:
            self.skipTest("Tk not installed")
        from brain import owner

        # Drive the real main loop, with the same arguments as python -m brain.owner.
        loop = tk.Tk.mainloop
        errors = []

        def run(window):
            def interact():
                try:
                    exercise(window)
                except Exception as exc:
                    errors.append(exc)
                finally:
                    window.destroy()

            window.report_callback_exception = lambda kind, value, tb: errors.append(value)
            window.update()
            window.after_idle(interact)
            loop(window)

        with (
            patch.object(sys, "argv", ["brain.owner", "--vault", str(self.root)]),
            patch.object(tk.Tk, "mainloop", run),
        ):
            if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
                self.skipTest("Tk requires a display")
            owner.main()
        if errors:
            raise errors[0]

    def select_row(self, window, index):
        window.items.selection_clear(0, "end")
        window.items.selection_set(index)
        window.items.event_generate("<<ListboxSelect>>")
        window.update()

    def click(self, window, code, action):
        self.assertTrue(window.buttons[action].winfo_ismapped())
        window.confirm.insert(0, code)
        window.buttons[action].invoke()
        window.update()

    def test_desktop_review_and_fresh_mcp(self):
        attack = '<script>alert(1)</script> [exit] $env(HOME) "Á"'
        first = self.cli("import", "Farol", PATH, raw=json.dumps(self.data).encode())["digest"]
        second = self.submit(summary=attack, body=BODY + "\n" + attack)
        self.assertEqual(self.file.read_bytes(), self.original)

        def review(window):
            self.select_row(window, 0)
            self.assertIn(p.canonical(attack), window.meta.get("1.0", "end"))
            self.assertIn("<script>", window.views[1].get("1.0", "end"))
            self.assertEqual(self.file.read_bytes(), self.original)
            self.click(window, second[:12], "reject")
            self.assertEqual(self.cli("review", second)["state"], "rejected")
            self.assertEqual(self.file.read_bytes(), self.original)
            self.select_row(window, 0)
            meta = window.meta.get("1.0", "end")
            for value in (
                first,
                PATH,
                "Farol",
                self.vault.vault_id,
                self.data["version"],
                p.sha(p.build(self.vault, self.data, self.original)[1]),
            ):
                self.assertIn(value, meta)
            self.assertIn(r"\ufeff---\r\n", window.views[0].get("1.0", "end"))
            self.assertIn(r"copy.  \r\n", window.views[1].get("1.0", "end"))
            self.assertEqual(window.views[1]["state"], "disabled")
            self.click(window, first[:12], "approve")
            self.assertIn("applied", window.status["text"])
            window.refresh(True)
            self.select_row(window, 1)
            self.assertIn(first, window.meta.get("1.0", "end"))
            self.assertIn("applied", window.meta.get("1.0", "end"))
            self.assertFalse(window.buttons["approve"].winfo_ismapped())

        self.desktop(review)
        note, hit = asyncio.run(retrieve(self.root, self.home))
        self.assertEqual(note["version"], p.sha(self.file.read_bytes()))
        self.assertEqual(
            (note["path"], hit["start_line"], hit["end_line"], hit["excerpt"]), (PATH, 8, 10, BODY)
        )

    def test_desktop_conflict_and_tamper(self):
        digest = self.submit()

        def exercise(window):
            self.select_row(window, 0)
            self.click(window, "wrong", "approve")
            self.assertIn("does not match", window.status["text"])
            self.assertEqual(self.file.read_bytes(), self.original)
            self.select_row(window, 0)
            self.file.write_bytes(self.original + b"changed")
            self.click(window, digest[:12], "approve")
            self.assertIn("Conflict", window.status["text"])
            self.assertEqual(self.file.read_bytes(), self.original + b"changed")
            self.select_row(window, 0)
            self.assertFalse(window.buttons["approve"].winfo_ismapped())
            self.file.write_bytes(self.original)
            self.select_row(window, 0)
            with p.inbox(self.vault) as db, db:
                db.execute(
                    "UPDATE proposals SET request=?",
                    (json.dumps(self.data | {"body": BODY + " changed"}).encode(),),
                )
            self.click(window, digest[:12], "approve")
            self.assertIn("Conflict", window.status["text"])
            self.assertEqual(self.file.read_bytes(), self.original)

        self.desktop(exercise)

    def test_desktop_stale_selection_and_competing_decision(self):
        ids = [self.submit(summary=str(n)) for n in range(16)]

        def exercise(window):
            self.assertEqual(window.items.size(), 15)
            self.select_row(window, 0)
            window.confirm.insert(0, ids[-1][:12])
            window.page(1)
            self.assertEqual(window.items.size(), 1)
            self.select_row(window, 0)
            self.assertEqual(window.confirm.get(), "")
            self.click(window, ids[-1][:12], "approve")
            self.assertEqual(self.file.read_bytes(), self.original)
            self.decide(ids[0], lambda _: "reject")
            self.click(window, ids[0][:12], "approve")
            self.assertIn("Conflict", window.status["text"])
            self.assertEqual(self.cli("review", ids[0])["state"], "rejected")
            self.assertEqual(self.file.read_bytes(), self.original)

        self.desktop(exercise)

    def test_desktop_recovery_and_cleanup(self):
        old = self.submit(summary="expire")
        digest = self.submit()
        child = self.child(digest, "after")
        child.communicate(f"approve {digest}\n".encode(), timeout=20)
        self.assertEqual(child.returncode, 43)
        current = self.file.read_bytes()

        def exercise(window):
            self.select_row(window, 0)
            self.assertEqual(self.cli("pending")[-1]["state"], "writing")
            window.retention()
            window.update()
            self.assertIn(old, window.meta.get("1.0", "end"))
            self.assertNotIn(digest, window.meta.get("1.0", "end"))
            self.click(window, "purge", "purge")
            self.assertEqual(self.cli("review", old)["state"], "expired")
            self.select_row(window, 0)
            self.click(window, digest[:12], "recover")
            self.assertIn("recovered", window.status["text"])
            self.assertEqual(self.file.read_bytes(), current)

        with patch.object(p, "now", return_value="2099-01-01T00:00:00.000000+00:00"):
            self.desktop(exercise)
