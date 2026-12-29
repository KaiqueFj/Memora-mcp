"""Transactional PostgreSQL replica. Each operation locks its authorized vault."""
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
import os
import re
import sys
import time

import psycopg
from psycopg.rows import dict_row

from .markdown import parse
from .publisher import Batch, MAX_BATCH, MAX_NOTES, UUID_PATTERN

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


class Denied(Exception):
    pass


class Conflict(Exception):
    pass


@contextmanager
def connect():
    with psycopg.connect(os.environ["MEMORA_DSN"], row_factory=dict_row, connect_timeout=3) as db:
        db.execute("SET LOCAL statement_timeout=4000; SET LOCAL lock_timeout=2000; SET LOCAL timezone='UTC'")
        yield db


def migrate(down=False):
    with connect() as db:
        db.execute("SELECT pg_advisory_xact_lock(30773001)")
        db.execute("CREATE TABLE IF NOT EXISTS memora_schema (version integer PRIMARY KEY)")
        version = db.execute("SELECT coalesce(max(version),0) AS v FROM memora_schema").fetchone()["v"]
        if version not in (0, 1):
            raise RuntimeError("Unsupported schema")
        if down and version:
            db.execute((MIGRATIONS / "001_replica.down.sql").read_text())
            db.execute("DELETE FROM memora_schema WHERE version=1")
        elif not down and not version:
            db.execute((MIGRATIONS / "001_replica.up.sql").read_text())
            db.execute("INSERT INTO memora_schema VALUES (1)")


@contextmanager
def authorized(vault_id, *, access=None, scope="notes:read", device=None, write=False):
    if not re.fullmatch(UUID_PATTERN, vault_id):
        raise Denied
    with connect() as db:
        params = [vault_id]
        if device is not None:
            if not device or access or scope != "publish":
                raise Denied
            condition = "v.publisher=%s"
            params.append(sha256(device.encode()).digest())
        else:
            if not access or scope not in access.scopes or access.claims["vault_id"] != vault_id:
                raise Denied
            condition = """w.issuer=%s AND w.subject=%s AND NOT EXISTS
                (SELECT 1 FROM revoked_tokens WHERE issuer=w.issuer AND jti=%s)"""
            params.extend((access.claims["iss"], access.subject, access.claims["jti"]))
        lock = "FOR UPDATE OF v" if write else "FOR SHARE OF v"
        row = db.execute(f"""SELECT v.vault_id, v.workspace_id, v.snapshot, v.synced,
                            v.publisher IS NOT NULL AS enrolled,
                            (SELECT batch_id::text FROM receipts r WHERE r.vault_id=v.vault_id
                             AND r.sequence=v.snapshot) AS last_batch
                            FROM vaults v JOIN workspaces w USING(workspace_id)
                            WHERE v.vault_id=%s AND v.enabled AND w.enabled AND {condition} {lock}""",
                         params).fetchone()
        if not row or (access and access.expires_at <= time.time()):
            raise Denied
        yield db, row


def manifest(db, vault):
    rows = db.execute("""SELECT path, d.doc_id::text, revision, version,
                       chunk_count=(SELECT count(*) FROM sections s
                       WHERE (s.vault_id,s.doc_id)=(d.vault_id,d.doc_id)) AS indexed
                       FROM documents d WHERE vault_id=%s AND path IS NOT NULL""", (vault,))
    return {row.pop("path"): row for row in rows}


def replace(db, vault, change):
    key = (vault, change.doc_id)
    prior = db.execute("SELECT revision,path,version FROM documents WHERE vault_id=%s AND doc_id=%s",
                       key).fetchone()
    if prior:
        if not prior["path"] or prior["revision"] + 1 != change.revision:
            raise Conflict
        db.execute("DELETE FROM documents WHERE vault_id=%s AND doc_id=%s", key)
    elif change.revision != 1:
        raise Conflict
    if change.body is None:
        if not prior or (prior["path"], prior["version"]) != (change.path, change.version):
            raise Conflict
        db.execute("INSERT INTO documents(vault_id,doc_id,revision) VALUES (%s,%s,%s)",
                   (*key, change.revision))
        return
    body = change.body.removeprefix("\ufeff")
    if body.count("[[") > 512:
        raise Conflict
    project, kind, tags, links, chunks, checkpoint = parse(change.path, body)
    if (len(chunks) > 256 or len(tags) + len(links) > 256
            or any(len(c[2]) > 512 for c in chunks)):
        raise Conflict
    db.execute("""INSERT INTO documents(vault_id,doc_id,revision,path,version,modified,body,
                  project,kind,tags,links,checkpoint,chunk_count)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
               (*key, change.revision, change.path, change.version, change.modified, body,
                project, kind, tags, links, checkpoint, len(chunks)))
    with db.cursor() as cursor:
        cursor.executemany("""INSERT INTO sections VALUES (%s,%s,%s,%s,%s,%s,%s,
            setweight(to_tsvector('simple',%s),'A') || to_tsvector('simple',%s))""",
            [(*key, change.revision, first, last, heading, text,
              Path(change.path).stem + " " + heading, text) for first, last, heading, text in chunks])


def apply_batch(vault, device, raw):
    with authorized(vault, device=device, scope="publish", write=True) as (db, row):
        batch = Batch.model_validate_json(raw)
        digest = sha256(batch.model_dump_json().encode()).digest()
        receipt = db.execute("""SELECT sequence,digest FROM receipts
                              WHERE vault_id=%s AND batch_id=%s""", (vault, batch.batch_id)).fetchone()
        if receipt:
            if receipt["digest"] != digest or receipt["sequence"] != batch.sequence:
                raise Conflict
        else:
            if batch.sequence != row["snapshot"] + 1 or batch.sequence > 100000:
                raise Conflict
            for change in batch.changes:
                replace(db, vault, change)
            usage = db.execute("""SELECT count(path) AS active, count(*) AS total,
                                sum(octet_length(body)) AS bytes FROM documents WHERE vault_id=%s""",
                               (vault,)).fetchone()
            if usage["active"] > MAX_NOTES or usage["total"] > 4096 or (usage["bytes"] or 0) > MAX_BATCH:
                raise Conflict
            db.execute("INSERT INTO receipts VALUES (%s,%s,%s,%s)",
                       (vault, batch.sequence, batch.batch_id, digest))
            db.execute("UPDATE vaults SET snapshot=%s,synced=clock_timestamp() WHERE vault_id=%s",
                       (batch.sequence, vault))
    return dict(sequence=batch.sequence, batch_id=batch.batch_id)


if __name__ == "__main__":
    if sys.argv[1:] not in (["migrate"], ["rollback"]):
        raise SystemExit("Choose migrate or rollback")
    migrate(sys.argv[1] == "rollback")
