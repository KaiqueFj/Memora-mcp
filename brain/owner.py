"""Review a local Memora inbox in a private desktop session."""

import argparse
import sqlite3
from pathlib import Path

try:
    import tkinter as tk
    from tkinter import ttk
except ImportError:
    raise SystemExit("Install Python with Tk support or use python -m brain.proposals.") from None

from . import proposals as p

PAGE = 15
INK = "#173347"
TEAL = "#08675d"
PAPER = "#f1f5f6"


def reader(parent, height):
    frame = ttk.Frame(parent)
    frame.pack(fill="both", expand=True)
    view = tk.Text(
        frame,
        font="TkFixedFont",
        width=1,
        height=height,
        padx=10,
        pady=7,
        wrap="char",
        relief="flat",
        foreground=INK,
        state="disabled",
        exportselection=False,
    )
    scroll = ttk.Scrollbar(frame, command=view.yview)
    view.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    view.pack(fill="both", expand=True)
    view.tag_configure("changed", background="#fff0c2")
    return view


def render(view, text=""):
    view.configure(state="normal")
    view.delete("1.0", "end")
    view.insert("1.0", text)
    view.configure(state="disabled")
    view.yview_moveto(0)


class Desktop(tk.Tk):
    def readprofile(self, *args):
        # Never execute optional Tk user startup scripts in the review window.
        pass

    def __init__(self, vault):
        super().__init__()
        if self.tk.call("info", "commands", "send"):
            self.tk.call("rename", "send", "")
        self.vault = vault
        self.title("Memora   /   Checkpoint review")
        self.minsize(860, 560)
        self.geometry(
            f"{min(1160, self.winfo_screenwidth() - 60)}x{min(780, self.winfo_screenheight() - 100)}"
        )
        self.configure(bg=PAPER)
        style = ttk.Style(self)
        style.configure("TFrame", background=PAPER)
        style.configure("TLabel", foreground=INK, background=PAPER)
        bar = tk.Frame(self, bg=INK, padx=16, pady=10)
        bar.pack(fill="x")
        tk.Label(
            bar,
            text="Memora   /   Checkpoint review",
            bg=INK,
            fg="white",
            font=("TkDefaultFont", 14, "bold"),
        ).pack(side="left")
        tk.Label(
            bar, text="LOCAL ONLY    /    Pause editors and sync before review", bg=INK, fg="white"
        ).pack(side="right")
        side = ttk.Frame(self, padding=12)
        side.pack(side="left", fill="y")
        for label, command in (
            ("Inbox", self.refresh),
            ("History", lambda: self.refresh(True)),
            ("Review cleanup", self.retention),
        ):
            ttk.Button(side, text=label, command=command).pack(fill="x", pady=2)
        self.heading = ttk.Label(side)
        self.heading.pack(pady=10)
        self.items = tk.Listbox(
            side,
            width=23,
            height=1,
            font="TkFixedFont",
            relief="flat",
            activestyle="none",
            selectbackground=TEAL,
            exportselection=False,
        )
        self.items.pack(fill="both", expand=True)
        self.items.bind("<<ListboxSelect>>", self.select)
        for step, label in ((1, "Next"), (-1, "Previous")):
            ttk.Button(side, text=label, command=lambda step=step: self.page(step)).pack(
                side="bottom", fill="x", pady=2
            )
        main = ttk.Frame(self, padding=(0, 12, 12, 12))
        main.pack(fill="both", expand=True)
        self.meta = reader(main, 8)
        panes = ttk.Frame(main)
        panes.pack(fill="both", expand=True, pady=8)
        self.views = []
        for heading in ("Saved original", "Proposed replacement"):
            pane = ttk.Frame(panes)
            pane.pack(side="left", fill="both", expand=True, padx=2)
            ttk.Label(pane, text=heading, foreground=TEAL).pack(anchor="w", pady=5)
            self.views.append(reader(pane, 15))
        self.status = ttk.Label(main, wraplength=590)
        self.status.pack(anchor="w", pady=6)
        actions = ttk.Frame(main)
        actions.pack(fill="x")
        self.prompt = ttk.Label(actions)
        self.prompt.pack(side="left")
        self.confirm = ttk.Entry(actions, width=16)
        self.confirm.pack(side="left", padx=8)
        self.buttons = {}
        for action in ("approve", "reject", "recover", "purge"):
            self.buttons[action] = ttk.Button(
                actions, text=action.title(), command=lambda a=action: self.commit(a)
            )
        self.refresh()

    def reset(self):
        self.reviewed = None
        self.batch = None
        self.confirm.delete(0, "end")
        self.confirm.configure(state="disabled")
        self.prompt.configure(text="")
        for button in self.buttons.values():
            button.pack_forget()
        for view in (self.meta, *self.views):
            render(view)
        render(
            self.meta,
            f"Vault   {p.canonical(str(self.vault.root))}\n\n"
            "Select a pending checkpoint to compare both versions.\n"
            "Select a writing record to review recovery.\n"
            "Import separately with brain.proposals, then click Inbox to refresh.\n"
            "History keeps receipts even after cleanup.",
        )
        self.message("Review text as untrusted data. No changes are applied on selection.")

    def message(self, text, warning=False):
        self.status.configure(text=text, foreground="#992e13" if warning else TEAL)

    def conflict(self):
        self.reset()
        self.message(
            "Conflict or inaccessible state. Check the file, inbox integrity and permissions. "
            "Refresh Inbox and inspect any writing record before retrying.",
            True,
        )

    def page(self, step):
        if self.offset + step * PAGE >= 0 and (step < 0 or self.more):
            self.refresh(self.history, self.offset + step * PAGE)

    def refresh(self, history=False, offset=0):
        self.reset()
        self.history, self.offset, self.more = history, offset, False
        self.items.delete(0, "end")
        self.heading.configure(
            text=f"{'History' if history else 'Inbox'}   /   Page {offset // PAGE + 1}"
        )
        try:
            with p.inbox(self.vault) as db:
                rows = db.execute(
                    """SELECT digest,state FROM proposals
                    WHERE (state IN ('pending','writing'))=?
                    ORDER BY rowid DESC LIMIT ? OFFSET ?""",
                    (not history, PAGE + 1, offset),
                ).fetchall()
            self.more = len(rows) > PAGE
            self.rows = rows[:PAGE]
            for digest, state in self.rows:
                self.items.insert("end", f"{state:<12}{digest[:10]}")
            if not rows:
                self.message("No records on this page.")
        except (OSError, sqlite3.Error, ValueError):
            self.conflict()

    def select(self, event):
        self.reset()
        if not self.items.curselection():
            return
        digest, state = self.rows[self.items.curselection()[0]]
        try:
            receipt, payload = p.preview(self.vault, digest)
            p.require(receipt["state"] == state)
        except (OSError, sqlite3.Error, ValueError):
            self.conflict()
            return
        header = (
            f"Digest   {digest}\nVault    {p.canonical(str(self.vault.root))}\n"
            f"ID       {self.vault.vault_id}\n"
        )
        if payload is None:
            render(self.meta, header + f"Outcome  {state}\nDecided  {receipt['decided']}")
            self.message("Permanent receipt. To change the checkpoint, review a fresh proposal.")
            return
        data, original, proposed, warning = payload
        render(
            self.meta,
            header + f"Project  {p.canonical(data['project'])}   {p.canonical(data['path'])}\n"
            f"Before   {data['version']}  ({len(original)} bytes)\n"
            f"After    {p.sha(proposed)}  ({len(proposed)} bytes)\n"
            f"Untrusted summary   {p.canonical(data['summary'])}",
        )
        lines = [raw.decode().splitlines(keepends=True) for raw in (original, proposed)]
        for index, view in enumerate(self.views):
            render(view, "\n".join(map(p.canonical, lines[index])))
            other = lines[1 - index]
            for n, line in enumerate(lines[index]):
                if n >= len(other) or other[n] != line:
                    view.tag_add("changed", f"{n + 1}.0", f"{n + 1}.end")
        self.reviewed = (digest, data["version"])
        if state == "writing":
            self.message(
                "Interrupted write. Recover checks the destination and retires the intent without writing again.",
                True,
            )
            self.allow(digest[:12], "recover")
        else:
            self.message(
                warning
                or "Quoted JSON lines show exact whitespace. Yellow marks differing line positions. Treat all text as untrusted.",
                bool(warning),
            )
            actions = ("reject",) if warning else ("reject", "approve")
            self.allow(digest[:12], *actions)

    def allow(self, code, *actions):
        self.confirm.configure(state="normal")
        self.prompt.configure(text=f"Type {code} to confirm")
        for action in actions:
            self.buttons[action].pack(side="right", padx=4)

    def retention(self):
        self.items.selection_clear(0, "end")
        self.reset()
        try:
            with p.inbox(self.vault) as db:
                self.batch = p.cleanup_batch(db)
        except (OSError, sqlite3.Error, ValueError):
            self.conflict()
            return
        if not self.batch:
            self.message("No payloads eligible for cleanup after 30 days.")
            return
        render(
            self.meta,
            f"Cleanup   /   {len(self.batch)} records   /   {p.canonical(str(self.vault.root))}\n"
            "Pending becomes expired. Terminal outcomes and all digests remain.\n\n"
            + "\n".join(f"{s:<12}{d}" for d, s in self.batch),
        )
        self.message(
            "Remove saved originals and requests from this inbox for records aged 30 days or more. "
            "Vault files and writing records stay untouched.",
            True,
        )
        self.allow("purge", "purge")

    def commit(self, action):
        code = self.confirm.get()
        self.confirm.delete(0, "end")
        if not self.buttons[action].winfo_ismapped():
            return
        if code != ("purge" if action == "purge" else self.reviewed[0][:12]):
            self.message(
                "Confirmation does not match. Check the selected record and try again.", True
            )
            return
        try:
            if action == "purge":
                p.cleanup(self.vault, self.batch)
                outcome = f"Removed {len(self.batch)} payloads. Receipts remain in History."
            else:
                receipt = p.decide(self.vault, *self.reviewed, action, require_open=True)
                outcome = f"Receipt   /   {receipt['state']}   /   {receipt['digest']}"
        except (OSError, sqlite3.Error, ValueError):
            self.conflict()
            return
        self.refresh()
        self.message(outcome)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", type=Path, required=True)
    args = parser.parse_args()
    try:
        Desktop(p.Vault(args.vault)).mainloop()
    except (OSError, ValueError, tk.TclError):
        parser.error("Check the local vault and desktop display, or use brain.proposals.")


if __name__ == "__main__":
    main()
