"""Owner terminal only. Import untrusted JSON separately from reviewing one checkpoint."""

import argparse
import codecs
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .cache import exclusive
from .markdown import parse
from .vault import HiddenPath, Vault

MAX_JSON = 65536
MAX_SOURCE = 49152
FIELDS = {"vault_id", "project", "path", "version", "summary", "timestamp", "body"}


def require(condition, message="Invalid proposal"):
    if not condition:
        raise ValueError(message)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def decode(raw):
    def unique(pairs):
        data = dict(pairs)
        require(len(data) == len(pairs))
        return data

    require(len(raw) <= MAX_JSON)
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    except (RecursionError, ValueError):
        raise ValueError("Invalid JSON proposal") from None
    require(isinstance(data, dict) and data.keys() == FIELDS)
    for key, value in data.items():
        require(
            isinstance(value, str)
            and (value.replace("\n", "") if key == "body" else value).isprintable()
        )
    require(1 <= len(data["summary"].strip()) and len(data["summary"]) <= 512)
    require(re.fullmatch("[0-9a-f]{64}", data["version"]))
    require(
        re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", data["timestamp"])
    )
    return data


def target(vault, data):
    project, path = data["project"], data["path"]
    require(data["vault_id"] == vault.vault_id, "Wrong vault")
    require(0 < len(project) <= 100 and project == project.strip() and "/" not in project)
    parts = vault._parts(path)
    require(
        len(parts) == 3
        and parts[0] in ("Projects", "01-Projects")
        and parts[1:] == (project, "Current-State.md"),
        "Unsupported checkpoint path",
    )
    return path


def build(vault, data, original):
    path = target(vault, data)
    require(sha(original) == data["version"], "Conflict: source version changed")
    text = original.decode("utf-8-sig")
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(newline)
    require(all(line.isprintable() for line in lines), "Unsupported characters or mixed newlines")
    require(
        lines[:5]
        == [
            "---",
            "schema: memora-checkpoint/v1",
            "type: checkpoint",
            "project: " + data["project"],
            "status: current",
        ]
        and len(lines) >= 8
        and lines[5].startswith("timestamp: ")
        and lines[6] == "---",
        "Expected the v1 checkpoint template",
    )
    before = parse(path, text)[-1]
    body = data["body"]
    require(
        body.startswith("# ")
        and body.partition("\n")[0][2:].strip()
        and body.partition("\n")[2].strip()
        and not body.endswith("\n"),
        "Expected heading and body",
    )
    updated = newline.join(
        [*lines[:5], "timestamp: " + data["timestamp"], "---", *body.split("\n")]
    )
    if text.endswith(newline):
        updated += newline
    for value in (text, updated):
        require(len(value) <= 12000 and len(value.splitlines()) <= 200, "Exceeds handoff limits")
    after = parse(path, updated)[-1]
    require(
        before and after and datetime.fromisoformat(after) > datetime.fromisoformat(before),
        "Expected a current checkpoint and newer UTC timestamp",
    )
    replacement = original[:3] if original.startswith(codecs.BOM_UTF8) else b""
    replacement += updated.encode()
    digest = sha(canonical(["memora-proposal/v1", data, sha(replacement)]).encode())
    return digest, replacement


def source(vault, path):
    file = vault._resolve(path)
    require(file.relative_to(vault.root).as_posix() == path, "Path alias")
    info = file.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Unsafe checkpoint")
    with file.open("rb") as stream:
        require(os.path.samestat(info, os.fstat(stream.fileno())), "Checkpoint changed")
        raw = stream.read(MAX_SOURCE + 1)
    require(len(raw) <= MAX_SOURCE, "Checkpoint too large")
    return file, info, raw


def unique_checkpoint(vault, data):
    # Inspect both project roots directly. A stale index or an incomplete walk
    # must not grant permission. Never descend into excluded directories.
    project = data["project"].casefold()
    queue = [vault.root]
    count = 0
    while queue:
        directory = queue.pop()
        for item in directory.iterdir():
            relative = item.relative_to(vault.root).as_posix()
            try:
                parts = vault._parts(relative)
            except ValueError:
                continue
            if parts[0].casefold() not in ("projects", "01-projects") or (
                len(parts) > 1 and parts[1].casefold() != project
            ):
                continue
            try:
                info = vault._check_path(item)
            except HiddenPath:
                continue
            count += 1
            require(count <= 512, "Project too large to check")
            if stat.S_ISDIR(info.st_mode):
                queue.append(item)
            elif item.suffix.casefold() == ".md" and relative != data["path"]:
                require(stat.S_ISREG(info.st_mode))
                text, _, _ = vault._read(relative)
                require(not parse(relative, text)[-1], "Competing current checkpoints")


def check(vault, data, original):
    unique_checkpoint(vault, data)
    file, info, raw = source(vault, data["path"])
    require(raw == original, "Conflict: source version changed")
    mode = stat.S_IMODE(info.st_mode)
    require(
        mode & stat.S_IWUSR and not mode & 0o7000 and os.access(file, os.W_OK),
        "Read-only or unsupported mode",
    )
    if os.name != "nt":
        require(info.st_uid == os.geteuid(), "Owner required")
    return file, mode, info.st_gid


@contextmanager
def inbox(vault):
    directory = Path.home().resolve(strict=True) / ".memora-approvals"
    require(
        not directory.is_relative_to(vault.root) and not vault.root.is_relative_to(directory),
        "Keep approval state outside the vault",
    )
    directory.mkdir(mode=0o700, exist_ok=True)
    info = vault._check_path(directory)
    if os.name != "nt":
        require(info.st_uid == os.geteuid() and not info.st_mode & 0o077, "Private inbox required")
    file = directory / (vault.vault_id + ".sqlite3")
    for suffix in ("", ".lock", "-journal", "-wal", "-shm"):
        try:
            info = vault._check_path(file.with_name(file.name + suffix))
        except FileNotFoundError:
            continue
        require(info.st_nlink == 1 and stat.S_ISREG(info.st_mode), "Unsafe inbox")
    with exclusive(file), closing(sqlite3.connect(file)) as db:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("""CREATE TABLE IF NOT EXISTS proposals(
            digest TEXT PRIMARY KEY, request BLOB, original BLOB, state TEXT,
            staged TEXT, decided TEXT)""")
        yield db


def submit(vault, project, path, raw):
    data = decode(raw)
    require((data["project"], target(vault, data)) == (project, path), "Owner selection mismatch")
    with inbox(vault) as db:
        _, _, original = source(vault, path)
        digest, _ = build(vault, data, original)
        check(vault, data, original)
        with db:
            db.execute(
                "INSERT OR IGNORE INTO proposals VALUES (?,?,?,'pending',NULL,NULL)",
                (digest, raw, original),
            )
        return receipt(db, digest)


def receipt(db, digest):
    row = db.execute("SELECT state,decided FROM proposals WHERE digest=?", (digest,)).fetchone()
    require(row, "Unknown proposal")
    return {"digest": digest, "state": row[0], "decided": row[1]}


def transition(db, digest, old, state, staged=None):
    with db:
        result = db.execute(
            "UPDATE proposals SET state=?, staged=?, decided=? WHERE digest=? AND state=?",
            (state, staged, datetime.now(timezone.utc).isoformat(), digest, old),
        )
        require(result.rowcount == 1, "Proposal state changed")


def load(db, vault, digest):
    row = db.execute(
        "SELECT request,original,staged FROM proposals WHERE digest=?", (digest,)
    ).fetchone()
    require(row, "Unknown proposal")
    raw, original, staged = row
    data = decode(raw)
    actual, replacement = build(vault, data, original)
    require(actual == digest, "Proposal integrity failure")
    return data, original, replacement, staged


def display(vault, digest, data, original, replacement):
    # A whole-file replacement diff. JSON strings expose CR, LF, BOM, trailing
    # spaces and non-ASCII characters. Never print raw note or proposal text.
    print("Vault", canonical(str(vault.root)), vault.vault_id)
    print("Project", canonical(data["project"]), "Path", canonical(data["path"]))
    print("Untrusted summary", canonical(data["summary"]))
    for sign, raw in (("-", original), ("+", replacement)):
        print(sign, sha(raw), len(raw), "bytes")
        for line in raw.decode().splitlines(keepends=True):
            print(sign, canonical(line))
    print("Digest", digest, flush=True)


def sync_directory(directory):
    if os.name != "nt":
        fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def verify_temp(vault, temp, replacement, created=None):
    info = vault._check_path(temp)
    require(
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= len(replacement),
        "Inspect interrupted temporary file",
    )
    with temp.open("rb") as stream:
        require(os.path.samestat(info, os.fstat(stream.fileno())), "Staged file changed")
        raw = stream.read(len(replacement) + 1)
    if created is None:
        require(replacement.startswith(raw), "Unexpected temporary file")
    else:
        require(os.path.samestat(info, created) and raw == replacement, "Staged file changed")


def recover(db, vault, digest, data, replacement, staged):
    # A durable intent is never permission to write again. Only recognize
    # the observed postimage, otherwise retire this ambiguous operation.
    file, _, current = source(vault, data["path"])
    require(re.fullmatch(r"\.memora-[0-9a-f]{32}\.tmp", staged))
    temp = file.with_name(staged)
    try:
        verify_temp(vault, temp, replacement)
    except FileNotFoundError:
        pass
    else:
        temp.unlink()
    sync_directory(file.parent)
    state = "recovered" if current == replacement else "interrupted"
    transition(db, digest, "writing", state)


def apply(db, vault, digest, data, original, replacement):
    file, mode, group = check(vault, data, original)
    temp = file.with_name(".memora-" + uuid.uuid4().hex + ".tmp")
    transition(db, digest, "pending", "writing", temp.name)
    with open(temp, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
        stream.write(replacement)
        stream.flush()
        created = os.fstat(stream.fileno())
        if os.name != "nt":
            if created.st_gid != group:
                os.fchown(stream.fileno(), -1, group)
            os.fchmod(stream.fileno(), mode)
        os.fsync(stream.fileno())
    try:
        # Re-resolve after staging. No cooperating writer can pass this
        # boundary concurrently. Other editors must be paused by the owner.
        require(check(vault, data, original) == (file, mode, group), "Target changed")
        verify_temp(vault, temp, replacement, created)
        os.replace(temp, file)
        sync_directory(file.parent)
    except (ValueError, OSError):
        recover(db, vault, digest, data, replacement, temp.name)
        raise
    transition(db, digest, "writing", "applied")


def review(vault, digest):
    require(re.fullmatch("[0-9a-f]{64}", digest), "Expected full digest")
    with inbox(vault) as db:
        data, original, replacement, staged = load(db, vault, digest)
        current = receipt(db, digest)
        if current["state"] == "writing":
            recover(db, vault, digest, data, replacement, staged)
            return receipt(db, digest)
        if current["state"] != "pending":
            return current
    _, _, latest = source(vault, data["path"])
    if latest != original:
        print("Conflict: the current file differs from this saved proposal.")
    display(vault, digest, data, original, replacement)
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return current
    try:
        choice = input("Type approve <full digest>, reject, or Enter to leave pending: ")
    except EOFError:
        return current
    if choice not in ("approve " + digest, "reject"):
        return current
    # Never hold a writer lock during human review. Check the saved payload
    # and state again after acquiring it, even for an already displayed ID.
    with inbox(vault) as db:
        data, original, replacement, _ = load(db, vault, digest)
        if receipt(db, digest)["state"] == "pending":
            if choice == "reject":
                transition(db, digest, "pending", "rejected")
            else:
                apply(db, vault, digest, data, original, replacement)
        return receipt(db, digest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", required=True, type=Path)
    commands = parser.add_subparsers(dest="action", required=True)
    add = commands.add_parser("import", help="read one UTF-8 JSON proposal from stdin")
    add.add_argument("project")
    add.add_argument("path")
    commands.add_parser("review").add_argument("digest")
    commands.add_parser("pending")
    args = parser.parse_args()
    try:
        vault = Vault(args.vault)
        if args.action == "import":
            result = submit(vault, args.project, args.path, sys.stdin.buffer.read(MAX_JSON + 1))
        elif args.action == "review":
            result = review(vault, args.digest)
        else:
            with inbox(vault) as db:
                result = [
                    dict(digest=d, state=s)
                    for d, s in db.execute(
                        "SELECT digest,state FROM proposals WHERE state IN ('pending','writing') ORDER BY rowid"
                    )
                ]
        print(canonical(result))
    except (OSError, sqlite3.Error, UnicodeError, KeyboardInterrupt):
        parser.error("Operation interrupted or inaccessible. Inspect pending before retrying.")
    except ValueError as exc:
        parser.error(canonical(str(exc)))


if __name__ == "__main__":
    main()
