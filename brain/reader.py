"""Read a single locked PostgreSQL snapshot per MCP invocation."""

from datetime import datetime, timezone

from mcp.server.auth.middleware.auth_context import get_access_token

from .markdown import citation, excerpt, search_terms
from .publisher import approved
from .replica import authorized


def scoped(operation):
    def call(self, *args, **kwargs):
        try:
            access = get_access_token()
            with authorized(access.claims["vault_id"], access=access) as (db, row):
                if row["last_batch"] and row["synced"] is None:
                    raise ValueError("Incomplete sync")
                identity = {key: str(row[key]) for key in ("workspace_id", "vault_id")}
                result = operation(self, db, identity, *args, **kwargs)
                synced = row["synced"]
                age = (datetime.now(timezone.utc) - synced).total_seconds() if synced else None
                return dict(
                    result,
                    snapshot_version=row["snapshot"],
                    last_sync_utc=synced.isoformat() if synced else None,
                    freshness="never" if age is None else "stale" if age > 300 else "recent",
                    source="last_synced_snapshot",
                )
        except Exception:
            # SDK tool errors are client-visible. Never expose SQL, arguments or credentials.
            raise ValueError("Request invalid or unavailable") from None

    return call


class Reader:
    @scoped
    def listing(self, db, identity, folder, limit, offset):
        if not 1 <= limit <= 100 or not 0 <= offset <= 1000000:
            raise ValueError
        rows = db.execute(
            """SELECT path FROM documents WHERE vault_id=%s
                            AND starts_with(path,%s) ORDER BY path COLLATE "C" """,
            (identity["vault_id"], approved(folder, folder=True)),
        )
        paths = [r["path"] for r in rows]
        return dict(
            paths=paths[offset : offset + limit],
            total=len(paths),
            truncated=len(paths) > offset + limit,
        )

    @scoped
    def read(
        self,
        db,
        identity,
        path,
        start_line,
        line_count,
        char_offset=0,
        *,
        page=None,
        paragraph=None,
    ):
        if page is not None or paragraph is not None:
            raise ValueError
        row = db.execute(
            """SELECT doc_id, revision, version, body FROM documents
                          WHERE vault_id=%s AND path=%s""",
            (identity["vault_id"], approved(path)),
        ).fetchone()
        source = dict(identity, path=path, doc_id=str(row["doc_id"]), revision=row["revision"])
        return excerpt(source, row["body"], row["version"], start_line, line_count, char_offset)

    def context(self, project, query, limit, offset):
        if not project.strip():
            raise ValueError("Project required")
        return self.search(query, limit, project=project, offset=offset, context=True)

    @scoped
    def search(
        self,
        db,
        identity,
        query,
        limit,
        folder="",
        *,
        project="",
        tag="",
        note_type="",
        offset=0,
        context=False,
    ):
        if not 1 <= limit <= 20 or not 0 <= offset <= 1000000:
            raise ValueError
        terms, identifier = search_terms(query, context, project, tag, note_type)
        args = dict(
            vault=identity["vault_id"],
            folder=approved(folder, folder=True),
            project=project.casefold(),
            kind=note_type.casefold(),
            tag=tag.lstrip("#").casefold(),
            terms=" | ".join(terms),
            identifier=f"(^|[^[:alnum:]_-]){identifier}($|[^[:alnum:]_-])" if identifier else "",
            limit=limit + 1,
            offset=offset,
            context=context,
        )
        conflict = False
        if context:
            count = db.execute(
                """SELECT count(*) AS n FROM documents WHERE vault_id=%(vault)s
                AND project=%(project)s AND kind='checkpoint' AND checkpoint<>''""",
                args,
            ).fetchone()["n"]
            conflict = count > 1
        args["conflict"] = conflict
        rows = db.execute(
            """
            WITH hits AS (
                SELECT d.path,d.version,d.modified,d.project,d.kind,d.tags,d.links,d.checkpoint,
                       s.doc_id,s.revision,s.first_line,s.last_line,s.heading,left(s.excerpt,1200) AS snippet,
                       (%(context)s AND kind='checkpoint') AS priority,
                       (%(context)s AND %(terms)s='' AND kind='checkpoint' AND heading<>'') AS headed,
                       ts_rank(keywords,q) AS rank,
                       (%(context)s AND (kind IN ('adr','decision') OR heading ILIKE 'ADR%%'
                                        OR path ILIKE '%%/Decisions.md')) AS decision,
                       CASE WHEN %(context)s THEN length(s.excerpt) ELSE 0 END AS size
                FROM documents d JOIN sections s USING(vault_id,doc_id,revision),
                     to_tsquery('simple',%(terms)s) q
                WHERE vault_id=%(vault)s AND starts_with(path,%(folder)s)
                  AND CASE WHEN %(identifier)s<>'' THEN
                      (regexp_replace(path,'^.*/|[.]md$','','gi') || ' ' || heading || ' ' || s.excerpt)
                         ~* %(identifier)s
                      ELSE %(terms)s='' OR keywords @@ q END
                  AND (%(project)s='' OR project=%(project)s)
                  AND (%(kind)s='' OR kind=%(kind)s)
                  AND (%(tag)s='' OR %(tag)s=ANY(tags))
                  AND (NOT %(context)s OR kind<>'checkpoint' OR (checkpoint<>'' AND NOT %(conflict)s))
            ), ranked AS (
                SELECT *,row_number() OVER (PARTITION BY doc_id ORDER BY rank DESC,headed DESC,
                                            decision DESC,size DESC,first_line) AS rn FROM hits
            )
            SELECT * FROM ranked WHERE NOT %(context)s OR rn=1
            ORDER BY priority DESC,rank DESC,decision DESC,size DESC,path COLLATE "C",first_line
            LIMIT %(limit)s OFFSET %(offset)s""",
            args,
        ).fetchall()
        results = []
        for r in rows[:limit]:
            source = dict(identity, path=r["path"], doc_id=str(r["doc_id"]), revision=r["revision"])
            results.append(
                citation(
                    source,
                    r["first_line"],
                    r["last_line"],
                    r["heading"],
                    r["snippet"],
                    r["version"],
                    r["modified"],
                    r["project"],
                    r["kind"],
                    r["tags"],
                    r["links"],
                    r["checkpoint"],
                )
            )
        return dict(
            query=query,
            method="keyword-postgres",
            checkpoint_conflict=conflict if context else None,
            results=results,
            has_more=len(rows) > limit,
        )
