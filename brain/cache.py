"""Lifecycle of the disposable SQLite index, including cross-process recovery."""

import errno
import os
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager

SCHEMA = 3
LOCK_SECONDS = 10


class CorruptCache(sqlite3.DatabaseError):
    """SQLite could open the cache but reported an integrity failure."""


class LockBusy(TimeoutError):
    pass


@contextmanager
def exclusive(file, *, wait=True):
    # The lock must survive closing and replacing a corrupt database. Never
    # unlink the lock file. The OS releases the byte-range lock on process exit.
    with file.with_name(file.name + ".lock").open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if not wait and exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise LockBusy from exc
                raise
        else:
            import fcntl

            deadline = time.monotonic() + LOCK_SECONDS
            while True:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if not wait:
                        raise LockBusy from None
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Index busy")
                    time.sleep(0.05)
        yield


def initialize(db):
    for table in ("chunks", "notes", "manifest"):
        db.execute(f"DROP TABLE IF EXISTS {table}")
    db.execute("""CREATE TABLE manifest(
        vault TEXT PRIMARY KEY, generation TEXT, checked REAL)""")
    db.execute("""CREATE TABLE notes(
        path TEXT PRIMARY KEY, version TEXT, modified INTEGER, project TEXT,
        kind TEXT, tags TEXT, links TEXT, stamp TEXT, checkpoint TEXT)""")
    db.execute("""CREATE VIRTUAL TABLE chunks USING fts5(
        path UNINDEXED, first UNINDEXED, last UNINDEXED, title, heading, body,
        tokenize='unicode61 remove_diacritics 2')""")
    db.execute(f"PRAGMA user_version={SCHEMA}")


def _state(db, vault_id, check):
    if check and db.execute("PRAGMA quick_check").fetchone() != ("ok",):
        raise CorruptCache("Index failed quick_check")
    (version,) = db.execute("PRAGMA user_version").fetchone()
    if version != SCHEMA:
        return None
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"manifest", "notes", "chunks"} <= tables:
        return None
    return db.execute(
        "SELECT generation, checked FROM manifest WHERE vault=?", (vault_id,)
    ).fetchone()


def access(vault, operation, *, check, rebuild):
    file = vault.index.resolve()
    if file.is_relative_to(vault.root):
        raise ValueError("Index must be outside vault")
    file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with exclusive(file):
        for attempt in range(2):
            try:
                with closing(sqlite3.connect(file, timeout=LOCK_SECONDS)) as db:
                    state = None if rebuild else _state(db, vault.vault_id, check)
                    result = operation(db, state)
                    result["recovered"] = bool(attempt)
                    return result
            except sqlite3.DatabaseError as error:
                code = getattr(error, "sqlite_errorcode", 0) & 255
                if attempt or (
                    code not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)
                    and not isinstance(error, CorruptCache)
                ):
                    raise
                # Keep the original bytes for inspection. Move the main file last.
                suffix = ".corrupt-" + uuid.uuid4().hex
                for ext in ("-journal", "-wal", "-shm", ""):
                    path = file.with_name(file.name + ext)
                    if path.exists():
                        path.rename(path.with_name(path.name + suffix))
