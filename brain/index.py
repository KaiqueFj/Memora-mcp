"""Stat-first retrieval over a versioned, per-vault FTS5 index."""

import json
import os
import re
import time
import uuid
from pathlib import Path

from . import cache, documents
from .markdown import citation, parse, search_terms

RECONCILE_SECONDS = 300


def location(vault_id):
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".cache")
    return base / "SecondBrain" / (vault_id + ".sqlite3")


def refresh(vault, db, state, force, context_project):
    now = time.time()
    generation, checked = state or ("", 0)
    full = force or not state or not 0 <= now - checked < RECONCILE_SECONDS
    previous = dict(db.execute("SELECT path,stamp FROM notes")) if state else {}
    manifest = vault.manifest()
    verify = set(vault.documents)  # Check selected originals even if timestamps are unchanged.
    if state and context_project and not full:
        # Promotions and supersessions both affect conflicts, even with identical stamps.
        verify |= {
            row[0]
            for row in db.execute(
                "SELECT path FROM notes WHERE kind='checkpoint' AND project IN (?, '')",
                (context_project,),
            )
        }
    dirty = [
        p
        for p, stamp in manifest.items()
        if full or not stamp or previous.get(p) != stamp or p in verify
    ]
    removed = previous.keys() - manifest.keys()
    deleted = len(removed)
    updated = skipped = 0

    if dirty or removed or full:
        # SQLite temp tables allow large rebuilds to spill to disk. No main DB
        # write transaction during file reads, hashing or Markdown parsing.
        db.execute(
            "CREATE TEMP TABLE incoming(path,version,modified,project,kind,tags,links,stamp,checkpoint)"
        )
        db.execute("CREATE TEMP TABLE sections(path,first,last,title,heading,body)")
        db.execute("CREATE TEMP TABLE discard(path PRIMARY KEY)")
        with db:
            budget = 8.0
            for path in dirty:
                selected = path in vault.documents
                old = None
                if path in previous:
                    (old,) = db.execute(
                        "SELECT version FROM notes WHERE path=?", (path,)
                    ).fetchone()
                try:
                    content, version, modified = vault._read(path)
                    if selected and (old != version or force):
                        kind = Path(path).suffix[1:].casefold()
                        started = time.monotonic()
                        try:
                            units = documents.extract(content, kind, min(budget, documents.TIMEOUT))
                        finally:
                            budget -= time.monotonic() - started
                except (ValueError, OSError):
                    skipped += 1
                    if path in previous:
                        removed.add(path)
                        deleted += 1
                    continue
                if old == version and not (selected and force):
                    if previous[path] != manifest[path]:
                        db.execute(
                            """INSERT INTO incoming SELECT path,version,?,project,
                                   kind,tags,links,?,checkpoint FROM notes WHERE path=?""",
                            (modified, manifest[path], path),
                        )
                    continue
                if path in previous:
                    removed.add(path)
                if selected:
                    project, tags, links, checkpoint = path.split("/")[1].casefold(), [], [], ""
                    chunks = [(number, number, "", text) for number, text in units]
                else:
                    project, kind, tags, links, chunks, checkpoint = parse(path, content)
                db.execute(
                    "INSERT INTO incoming VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        path,
                        version,
                        modified,
                        project,
                        kind,
                        json.dumps(tags),
                        json.dumps(links),
                        manifest[path],
                        checkpoint,
                    ),
                )
                title = "" if selected else Path(path).stem
                db.executemany(
                    "INSERT INTO sections VALUES(?,?,?,?,?,?)",
                    ((path, a, b, title, h, body) for a, b, h, body in chunks),
                )
                updated += 1
            db.executemany("INSERT INTO discard VALUES(?)", ((p,) for p in removed))
        if (
            updated
            or removed
            or not state
            or db.execute("SELECT 1 FROM incoming LIMIT 1").fetchone()
        ):
            generation = uuid.uuid4().hex
        if full:
            checked = now
        deadline = time.monotonic() + cache.LOCK_SECONDS
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                if not state:
                    cache.initialize(db)
                if removed:
                    db.execute("DELETE FROM chunks WHERE path IN discard")
                    db.execute("DELETE FROM notes WHERE path IN discard")
                db.execute("INSERT OR REPLACE INTO notes SELECT * FROM incoming")
                db.execute("INSERT INTO chunks SELECT * FROM sections")
                db.execute(
                    "INSERT OR REPLACE INTO manifest VALUES(?,?,?)",
                    (vault.vault_id, generation, checked),
                )
        finally:
            db.set_progress_handler(None, 0)
    return dict(
        updated=updated,
        deleted=deleted,
        skipped_notes=skipped,
        generation=generation,
        hashed=len(dirty),
        freshness="hash-scan" if full else "stat-scan",
        last_full_scan=checked,
        reconcile_seconds=RECONCILE_SECONDS,
    )


def _location(vault, path, kind, number, version, project, offset):
    return dict(
        vault.identity(path),
        note_type=kind,
        version=version,
        project=project,
        char_offset=offset,
        **{"page" if kind == "pdf" else "paragraph": number},
    )


def document_units(vault, path=None, number=None, offset=0):
    """Use the same verified extraction for listing, citation and source read."""

    def retrieve(db, state):
        refresh(vault, db, state, False, "")
        if path is None:
            return {
                "paths": {
                    p for (p,) in db.execute("SELECT path FROM notes") if p in vault.documents
                }
            }
        row = db.execute(
            """SELECT body, kind, version, project FROM chunks JOIN notes n ON n.path=chunks.path
               WHERE n.path=? AND first=?""",
            (path, number),
        ).fetchone()
        if not row or not 0 <= offset < len(row[0]):
            raise ValueError("Document location unavailable")
        text, kind, version, project = row
        return dict(
            _location(vault, path, kind, number, version, project, offset),
            text=text[offset:],
            truncated=False,
        )

    return cache.access(vault, retrieve, check=False, rebuild=False)


def run(
    vault,
    *,
    rebuild=False,
    force=False,
    query=None,
    limit=5,
    folder="",
    project="",
    tag="",
    note_type="",
    offset=0,
    context=False,
):
    if not 1 <= limit <= 20 or not 0 <= offset <= 1000000:
        raise ValueError("Invalid pagination")
    if folder:
        try:
            folder = vault._resolve(folder, directory=True).relative_to(vault.root).as_posix() + "/"
        except FileNotFoundError:
            folder += "/"  # Valid but absent folder matches no manifest paths.
    terms, identifier = search_terms(query, context, project, tag, note_type)

    def retrieve(db, state):
        stats = refresh(vault, db, state, force, project.casefold() if context else "")
        if query is None:
            return dict(
                stats,
                database=str(vault.index),
                schema=cache.SCHEMA,
                health=db.execute("PRAGMA quick_check").fetchone()[0],
                notes=db.execute("SELECT count(*) FROM notes").fetchone()[0],
                chunks=db.execute("SELECT count(*) FROM chunks").fetchone()[0],
            )
        filters = ["1"]
        args = []
        if terms:
            filters.append("chunks MATCH ?")
            args.append(" OR ".join(f'"{word}"' for word in terms))
        if identifier:
            exact = re.compile(r"(?<![\w-])" + re.escape(identifier) + r"(?![\w-])", re.I)
            db.create_function("exact_id", 1, lambda text: bool(exact.search(text)))
            filters.append("exact_id(title || ' ' || heading || ' ' || body)")
        for col, value in (("project", project), ("kind", note_type)):
            if value:
                filters.append(col + "=?")
                args.append(value.casefold())
        if tag:
            filters.append("EXISTS(SELECT 1 FROM json_each(tags) WHERE value=?)")
            args.append(tag.lstrip("#").casefold())
        if folder:
            filters.append("instr(n.path,?)=1")
            args.append(folder)
        excerpt = "snippet(chunks,5,'','',' ... ',40)" if terms else "body"
        if terms and vault.documents:
            # Mark matches on the complete unit, then return a verbatim substring.
            excerpt = f"CASE WHEN lower(substr(n.path,-3))='.md' THEN {excerpt} ELSE highlight(chunks,5,char(31),'') END"
        order = "bm25(chunks,0,0,0,2,3,1)," if terms else ""
        conflict = False
        if context:
            (count,) = db.execute(
                """SELECT count(*) FROM notes WHERE project=?
                                  AND kind='checkpoint' AND checkpoint!=''""",
                (project.casefold(),),
            ).fetchone()
            conflict = count > 1
            filters.append("(kind!='checkpoint' OR (checkpoint!='' AND ?))")
            args.append(count == 1)
            order = "CASE WHEN kind='checkpoint' THEN 0 ELSE 1 END," + order
            if not terms:
                # The front matter can be longer than a short headed decision.
                order += "CASE WHEN kind='checkpoint' AND heading!='' THEN 0 ELSE 1 END,"
            order += """CASE WHEN kind IN ('adr','decision') OR heading LIKE 'ADR%'
                        OR n.path LIKE '%/Decisions.md' THEN 0 ELSE 1 END, length(body) DESC,"""
        sql = f"""SELECT n.path, first, last, heading, {excerpt}, version, modified,
                  project, kind, tags, links, checkpoint FROM chunks JOIN notes n ON chunks.path=n.path
                  WHERE {" AND ".join(filters)} ORDER BY {order} n.path, first"""
        results = []
        seen = set()
        remaining = offset

        def cite(row):
            p, a, b, h, s, v, m, proj, k, t, links_json, checkpoint = row
            if p in vault.documents:
                position = s.find("\x1f")
                text = s.replace("\x1f", "")
                if identifier:
                    position = exact.search(text).start()
                start = max(0, position - 100)
                return dict(
                    _location(vault, p, k, a, v, proj, start),
                    excerpt=text[start : start + 1200],
                    modified_ns=str(m),
                    checkpoint_utc=None,
                )
            return citation(
                vault.identity(p),
                a,
                b,
                h,
                s,
                v,
                m,
                proj,
                k,
                json.loads(t),
                json.loads(links_json),
                checkpoint,
            )

        for row in db.execute(sql, args):
            p = row[0]
            if context and p in seen:
                continue
            seen.add(p)
            if remaining:
                remaining -= 1
                continue
            results.append(cite(row))
            if len(results) > limit:
                break
        method = "keyword-fts5"
        if (
            not vault.documents
            and vault.hybrid is not None
            and project
            and not (context or folder or tag or note_type or offset)
            and limit == 5
            and len(results) < limit
            and len(query) <= 300
            and len(query.split()) >= 2
            and not any(c.isdigit() for c in query)
        ):
            extra = vault.hybrid.best(vault, db, project.casefold(), query, results)
            if extra is not None:
                results.append(cite(extra))
                method = "hybrid-e5"
        return dict(
            stats,
            query=query,
            method=method,
            source="index",
            checkpoint_conflict=conflict if context else None,
            results=results[:limit],
            has_more=len(results) > limit,
        )

    return cache.access(vault, retrieve, check=query is None, rebuild=rebuild)
