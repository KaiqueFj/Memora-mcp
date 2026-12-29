"""One explicit, bounded reconciliation pass. No vault writes or directory scans."""

import argparse
import json
import os
import re
import sqlite3
import ssl
import time
from collections import Counter
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .cache import LockBusy, exclusive
from .markdown import parse
from .vault import MAX_FILE_BYTES, HiddenPath, Vault

MAX_BATCH = 524288
MAX_SOURCE = 524288
MAX_NOTES = 32
MAX_SNAPSHOTS = 100000
UUID_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"


def endpoint(url):
    u = urlsplit(url)
    if (
        not url.isascii()
        or "\\" in url
        or any(c.isspace() for c in url)
        or not u.hostname
        or u.username is not None
        or u.query
        or u.fragment
        or not (u.scheme == "https" or (u.scheme == "http" and u.hostname == "127.0.0.1"))
    ):
        raise ValueError("HTTPS required outside IPv4 loopback")
    return u


def tls_context():
    ca = os.environ.get("MEMORA_CA_FILE")
    return ssl.create_default_context(cafile=ca) if ca else None


def approved(path, folder=False):
    if not path and folder:
        return ""
    Vault._parts(path)
    if (
        len(path.encode()) > 512
        or any(not c.isprintable() or c in '<>"|?*' for c in path)
        or (not folder and not path.casefold().endswith(".md"))
    ):
        raise ValueError("Invalid publication path")
    return path + "/" if folder else path


class Change(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    doc_id: str = Field(pattern=UUID_PATTERN)
    revision: int = Field(ge=1, le=2**63 - 1)
    path: str
    version: str = Field(pattern=r"^[a-f0-9]{64}$")
    body: str | None
    modified: int = Field(default=0, ge=0, le=2**63 - 1)

    @model_validator(mode="after")
    def validate_source(self):
        approved(self.path)
        if self.body is not None:
            raw = self.body.encode()
            if len(raw) > MAX_FILE_BYTES or b"\0" in raw or sha256(raw).hexdigest() != self.version:
                raise ValueError("Invalid content")
        return self


class Batch(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    batch_id: str = Field(pattern=UUID_PATTERN)
    sequence: int = Field(ge=1, le=2**63 - 1)
    changes: list[Change] = Field(max_length=2 * MAX_NOTES)
    more: bool = False

    def encode(self):
        # Preserve the original receipt digest for single and final batches.
        return self.model_dump_json(exclude=None if self.more else {"more"}).encode()

    @model_validator(mode="after")
    def unique(self):
        if len({c.doc_id for c in self.changes}) != len(self.changes):
            raise ValueError("Duplicate document")
        return self


def indexed_source(change):
    body = change.body.removeprefix("\ufeff")
    if body.count("[[") > 512:
        raise ValueError("Too many links")
    project, kind, tags, links, chunks, checkpoint = parse(change.path, body)
    if len(chunks) > 256 or len(tags) + len(links) > 256 or any(len(c[2]) > 512 for c in chunks):
        raise ValueError("Note exceeds indexing limits")
    return body, project, kind, tags, links, chunks, checkpoint


def differences(vault, allow, manifest):
    if not isinstance(allow, list) or len(allow) > MAX_NOTES or len(set(allow)) != len(allow):
        raise ValueError("Explicit, unique file list required")
    current = {}
    missing = set()
    size = 0
    for name in sorted(allow):
        path = approved(name)
        try:
            resolved = vault._resolve(path)
        except HiddenPath:
            # A positive exclusion withdraws the old copy without reading its bytes.
            continue
        except FileNotFoundError as exc:
            source = vault.root / path
            if exc.filename != str(source):
                raise
            source.parent.stat()  # Missing storage is not evidence of a deletion.
            missing.add(path)
            continue
        if resolved.relative_to(vault.root).as_posix() != path:
            raise ValueError("Use the canonical path")
        body, version, modified = vault._read(path)
        size += len(body.encode())
        if size > MAX_SOURCE:
            raise ValueError("Vault exceeds source limit")
        if version != sha256(body.encode()).hexdigest():
            body = "\ufeff" + body  # Preserve the exact Phase 2 byte hash.
        current[path] = dict(body=body, version=version, modified=modified)

    gone = set(manifest) - set(current)
    # A retry after an acknowledged deletion can still list the absent leaf.
    # Never infer bulk removal or replace published notes with misspelled paths.
    if len(missing & gone) > 1 or (gone and missing - manifest.keys()):
        raise OSError("Review missing files and update the allowlist")
    new = set(current) - set(manifest)
    old_hashes = Counter(row["version"] for row in manifest.values())
    new_hashes = Counter(row["version"] for row in current.values())
    renamed = {
        manifest[p]["version"]: p
        for p in gone
        if old_hashes[manifest[p]["version"]] == new_hashes[manifest[p]["version"]] == 1
    }
    updates = []
    for path, data in current.items():
        previous = renamed.get(data["version"]) if path in new else path
        row = manifest.get(previous)
        if row and previous == path and row["version"] == data["version"] and row["indexed"]:
            continue
        gone.discard(previous)
        updates.append(
            Change(
                doc_id=row["doc_id"] if row else str(uuid4()),
                revision=row["revision"] + 1 if row else 1,
                path=path,
                **data,
            )
        )
    return [
        Change(
            body=None,
            doc_id=manifest[p]["doc_id"],
            revision=manifest[p]["revision"] + 1,
            path=p,
            version=manifest[p]["version"],
        )
        for p in sorted(gone)
    ] + updates


def batches(sequence, changes, sizes):
    batch = Batch(sequence=sequence, batch_id=str(uuid4()), changes=changes)
    if len(batch.encode()) <= MAX_BATCH:
        return [batch]

    # Preflight the entire split before the first POST. Free space before growing
    # other documents, including when the previous snapshot was already full.
    def growth(change):
        size = len(change.body.removeprefix("\ufeff").encode()) if change.body is not None else 0
        return change.body is not None, size - sizes.get(change.doc_id, 0)

    planned = []
    for change in sorted(changes, key=growth):
        if change.body is not None:
            indexed_source(change)
        if (
            not planned
            or len(planned[-1].encode()) + 1 + len(change.model_dump_json().encode()) > MAX_BATCH
        ):
            planned.append(
                Batch(
                    sequence=sequence + len(planned), batch_id=str(uuid4()), changes=[], more=True
                )
            )
        planned[-1].changes.append(change)
    planned[-1].more = False
    if any(len(part.encode()) > MAX_BATCH for part in planned):
        raise ValueError("Single change exceeds batch limit")
    return planned


def request(client, method, route, content=None):
    for attempt in range(3):
        try:
            response = client.request(method, route, content=content)
            if response.status_code not in (502, 503, 504):
                response.raise_for_status()
                return response.json()
        except httpx.TransportError:
            if attempt == 2:
                raise
        if attempt < 2:
            time.sleep(0.25 * 2**attempt)
    raise RuntimeError("Retry limit reached")


def resulting_manifest(previous, changes):
    changed = {c.doc_id for c in changes}
    result = {p: row for p, row in previous.items() if row["doc_id"] not in changed}
    for c in changes:
        if c.body is not None:
            result[c.path] = dict(
                doc_id=c.doc_id, version=c.version, revision=c.revision, indexed=True
            )
    return result


def save_state(db, sequence, manifest, pending, expected):
    # Commit separately before sending and after ACK. Never keep SQLite open for writes over HTTP.
    with db:
        result = db.execute(
            "UPDATE publisher SET seq=?,manifest=?,pending=? WHERE id=1 AND pending IS ?",
            (sequence, json.dumps(manifest), pending, expected),
        )
        if result.rowcount != 1:
            raise RuntimeError("Publisher state changed unexpectedly")


def publish(root, allow, state, base, vault_id, token):
    if endpoint(base).path or not token or not re.fullmatch(UUID_PATTERN, vault_id):
        raise ValueError("Invalid service configuration")
    vault = Vault(root)
    state = state.resolve()
    if state.is_relative_to(vault.root):
        raise ValueError("Store publisher state outside the vault")
    url = f"{base}/mcp/vaults/{vault_id}/"
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    with (
        exclusive(state, wait=False),
        closing(sqlite3.connect(state)) as db,
        httpx.Client(
            base_url=url, headers=headers, timeout=10, trust_env=False, verify=tls_context() or True
        ) as client,
    ):
        db.execute(
            "CREATE TABLE IF NOT EXISTS publisher (id INTEGER PRIMARY KEY, target, seq, manifest, pending)"
        )
        target = url + vault.vault_id
        with db:
            db.execute("INSERT OR IGNORE INTO publisher VALUES (1,?,0,'{}',NULL)", (target,))
        bound, seq, manifest, pending = db.execute(
            "SELECT target,seq,manifest,pending FROM publisher"
        ).fetchone()
        if bound != target:
            raise ValueError("Publisher state belongs to a different replica")
        server = request(client, "GET", "manifest")
        remote = server["documents"]
        previous = json.loads(manifest)
        old = Batch.model_validate_json(pending) if pending else None
        recovered = (
            old and server["sequence"] == old.sequence and server["last_batch"] == old.batch_id
        )
        if recovered:
            previous = resulting_manifest(previous, old.changes)
        elif server["sequence"] != seq and (remote or seq):
            raise ValueError("Unexpected replica sequence")
        # A missing derived section is repairable. Divergent source state needs operator review.
        if previous != {p: dict(row, indexed=True) for p, row in remote.items()}:
            raise ValueError("Replica manifest diverged")
        changes = differences(vault, allow, remote)
        if recovered and not old.more and not changes:
            save_state(db, old.sequence, previous, None, pending)
            return dict(sequence=old.sequence, batch_id=old.batch_id)
        if (
            "remaining_ids" in server
            and sum(c.revision == 1 for c in changes) > server["remaining_ids"]
        ):
            raise ValueError("Document identity limit reached")
        plan = batches(server["sequence"] + 1, changes, server.get("sizes", {}))
        if plan[-1].sequence > MAX_SNAPSHOTS:
            raise ValueError("Snapshot limit reached")
        # Never resend unapproved bytes. Reuse the pending key only for an identical scan.
        if old and old.sequence == plan[0].sequence:
            created = {c.path: c.doc_id for c in old.changes if c.revision == 1}
            for change in plan[0].changes:
                if change.revision == 1 and change.path in created:
                    change.doc_id = created[change.path]
            if old.changes == plan[0].changes and old.more == plan[0].more:
                plan[0] = old
        for batch in plan:
            encoded = batch.encode()
            save_state(db, batch.sequence - 1, previous, encoded, pending)
            ack = request(client, "POST", "sync", encoded)
            if ack != {"sequence": batch.sequence, "batch_id": batch.batch_id}:
                raise ValueError("Invalid acknowledgement")
            previous = resulting_manifest(previous, batch.changes)
            save_state(db, batch.sequence, previous, None, encoded)
            pending = None
        return ack


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("allowlist", type=Path)
    parser.add_argument("state", type=Path)
    args = parser.parse_args()
    start = time.monotonic()
    try:
        allow = json.loads(args.allowlist.read_text("utf8"))
        result = publish(
            args.root,
            allow,
            args.state,
            os.environ["MEMORA_BASE"],
            os.environ["MEMORA_VAULT"],
            os.environ["MEMORA_DEVICE"],
        )
        print(
            f"Acknowledged snapshot {result['sequence']} selected={len(allow)} "
            f"elapsed_ms={int((time.monotonic() - start) * 1000)}"
        )
    except LockBusy:
        raise SystemExit("Publisher busy. Retry after the current sync finishes.") from None
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 429:
            raise SystemExit(
                "Sync rate limited. Retry in one minute with the same state."
            ) from None
        raise SystemExit(
            f"Sync rejected (HTTP {exc.response.status_code}). Preserve publisher state."
        ) from None
    except httpx.TransportError:
        raise SystemExit(
            "Sync interrupted. Retry with the same state after checking service availability."
        ) from None
    except OSError:
        raise SystemExit(
            "Storage unavailable or ambiguous deletion. Check mounts and review the allowlist before retrying."
        ) from None
    except Exception:
        raise SystemExit(
            "Sync failed. Check enrollment, scope, limits and replica state."
        ) from None
