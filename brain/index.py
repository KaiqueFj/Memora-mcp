"""Disposable, per-vault SQLite cache. All reconciliation happens under one writer lock."""
import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from .markdown import parse


def location(root):
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".cache")
    name = hashlib.sha256(str(root).encode()).hexdigest()
    return base / "SecondBrain" / (name + ".sqlite3")


def refresh(vault, db, rebuild):
    db.execute("BEGIN IMMEDIATE")
    if rebuild:
        db.execute("DROP TABLE IF EXISTS chunks")
        db.execute("DROP TABLE IF EXISTS notes")
    db.execute("""CREATE TABLE IF NOT EXISTS notes(
        path TEXT PRIMARY KEY, version TEXT, modified INTEGER, project TEXT,
        kind TEXT, tags TEXT, links TEXT)""")
    db.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5(
        path UNINDEXED, first UNINDEXED, last UNINDEXED, title, heading, body,
        tokenize='unicode61 remove_diacritics 2')""")
    old = {p: (v, m) for p, v, m in db.execute("SELECT path,version,modified FROM notes")}
    changed = skipped = 0
    for path in vault.paths():
        try:
            content, version, modified = vault._read(path)
        except (ValueError, OSError):
            skipped += 1
            continue
        previous = old.pop(path, None)
        if previous and previous[0] == version:
            if previous[1] != modified:
                db.execute("UPDATE notes SET modified=? WHERE path=?", (modified, path))
            continue
        project, kind, tags, links, chunks = parse(path, content)
        if previous:
            db.execute("DELETE FROM chunks WHERE path=?", (path,))
        db.execute("INSERT OR REPLACE INTO notes VALUES(?,?,?,?,?,?,?)",
                   (path, version, modified, project, kind, json.dumps(tags), json.dumps(links)))
        db.executemany("INSERT INTO chunks VALUES(?,?,?,?,?,?)",
                       ((path, a, b, Path(path).stem, h, body) for a,b,h,body in chunks))
        changed += 1
    for path in old:
        db.execute("DELETE FROM chunks WHERE path=?", (path,))
        db.execute("DELETE FROM notes WHERE path=?", (path,))
    return dict(updated=changed, deleted=len(old), skipped_notes=skipped)


def run(vault, *, rebuild=False, query=None, limit=5, folder="", project="", tag="",
        note_type="", offset=0, context=False):
    if not 1 <= limit <= 20 or not 0 <= offset <= 1000000:
        raise ValueError("Invalid pagination")
    if folder:
        folder = vault._resolve(folder, directory=True).relative_to(vault.root).as_posix() + "/"
    terms = re.findall(r"[^\W_]+", (query or "")[:300])[:24]
    if query is not None and not terms and (not context or query):
        raise ValueError("Provide at least one search term")
    file = vault.index.resolve()
    if file.is_relative_to(vault.root):
        raise ValueError("Index must be outside vault")
    file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(file, timeout=60)) as db, db:
        stats = refresh(vault, db, rebuild)
        if query is None:
            return dict(stats, database=str(file), health=db.execute("PRAGMA quick_check").fetchone()[0],
                        notes=db.execute("SELECT count(*) FROM notes").fetchone()[0],
                        chunks=db.execute("SELECT count(*) FROM chunks").fetchone()[0])
        filters = ["1"]
        args = []
        if terms:
            filters.append("chunks MATCH ?")
            args.append(" OR ".join(f'"{word}"' for word in terms))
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
        order = "bm25(chunks,0,0,0,2,3,1)," if terms else ""
        if context:
            order += """CASE WHEN kind IN ('adr','decision') OR heading LIKE 'ADR%'
                        OR n.path LIKE '%/Decisions.md' THEN 0 ELSE 1 END, length(body) DESC,"""
        sql = f"""SELECT n.path, first, last, heading, {excerpt}, version, modified,
                  project, kind, tags, links FROM chunks JOIN notes n ON chunks.path=n.path
                  WHERE {' AND '.join(filters)} ORDER BY {order} n.path, first"""
        results = []
        seen = set()
        for p,a,b,h,s,v,m,proj,k,t,l in db.execute(sql, args):
            if context and p in seen:
                continue
            seen.add(p)
            if offset:
                offset -= 1
                continue
            results.append(dict(path=p, start_line=a, end_line=b, heading=h[:512],
                                excerpt=s[:1200], version=v, modified_ns=str(m),
                                project=proj[:256], note_type=k[:128],
                                tags=[x[:128] for x in json.loads(t)[:16]],
                                links=[x[:256] for x in json.loads(l)[:12]]))
            if len(results) > limit:
                break
        return dict(query=query[:300], method="keyword-fts5", skipped_notes=stats["skipped_notes"],
                    results=results[:limit], has_more=len(results)>limit)
