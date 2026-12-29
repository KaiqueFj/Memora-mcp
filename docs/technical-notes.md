# Memora technical notes

Original local-first proof of concept for a personal, editable Obsidian knowledge vault.
The bundled demo vault is entirely synthetic: it is not a copy of a real vault or a statement about any production system.

## Try it on Windows

From this directory:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe tests\smoke_mcp.py
```

Open **demo-vault** as an additional vault in Obsidian if you want to edit an isolated example.
Search returns indexed evidence. Read the note to verify it. The server needs no API key or hosted service.

## Local index

Run these commands from the project directory. The benchmark uses a separate temporary vault.

```powershell
$env:BRAIN_VAULT = "$PWD/demo-vault"
.venv/Scripts/python server.py status
.venv/Scripts/python server.py refresh
.venv/Scripts/python server.py rebuild
.venv/Scripts/python -m tests.benchmark
.venv/Scripts/python server.py
```

The last command serves stdio. Use absolute paths for the interpreter and server in clients.
Status reconciles metadata and reports SQLite quick_check, schema, skipped reads, attempted hashes
and generation. Refresh forces a hash pass. Rebuild parses all eligible notes again.
Stop older clients before upgrading. Schema or vault mismatch rebuilds the disposable cache.
Rollback by stopping clients, moving the cache and sidecars aside and starting the earlier version.

The cache under %LOCALAPPDATA%/SecondBrain (fallback ~/.cache/SecondBrain) is keyed by the
canonical vault path. It holds plaintext excerpts and metadata, potentially including deleted
content in free pages. Protect the directory like the vault. Use a trusted private cache location.
The document key is (workspace_id = local, vault_id = canonical path digest, path).
Renames change that key. A version is the SHA-256 digest of the original bytes.
Every search, context or status call walks eligible paths. A stat-scan compares device, file ID,
size, mtime and change time. New, changed or unreliable entries require reads. Project context
also rechecks indexed current checkpoints in that project to catch supersession. No watcher is required.
A hash-scan runs on first use, clock rollback and the first request at least 300 seconds after
the previous full scan started (last_full_scan, Unix seconds). There is no background timer.
Same-stat rewrites can yield stale hits or misses until then. Neither scan is a filesystem snapshot.
Check the live read_note version before relying on citations. Force refresh for an immediate check.

An OS file lock serializes local clients across refresh and recovery. Contenders time out after
about ten seconds. Parsing stages rows in SQLite temp tables before a single atomic publish
with a ten-second SQLite progress budget. Interruptions roll back the publish. Recognized physical
corruption quarantines the database and sidecars under .corrupt-* and retries once. Protect these
copies too. Busy and permission errors propagate. Keep this cache on a trusted local filesystem.

## Project checkpoints

Review every field and manually save only in the synthetic vault under `01-Projects/<project>/Current-State.md`.
The server never writes notes. Replace the prior version in place or mark its status superseded before
saving a successor. Keep one current checkpoint per project. The folder and project must match exactly.
Use UTC and record the source revision. Adapt this v1 template.

```markdown
---
schema: memora-checkpoint/v1
type: checkpoint
project: Demo
status: current
timestamp: 2026-01-01T00:00:00Z
---
# <task>
Supersedes — <path and version or none>
Decision — <choice and rationale>
Change — <what changed and commit>
Evidence — <command, revision, environment, actual passes, failures and skips>
Open issue — <risks and unverified assumptions>
Next — <specific action>
Sources — <vault-relative paths and lines>
```

Project context prioritizes an eligible checkpoint, excludes historical or invalid checkpoint
metadata and withholds competing current checkpoints (checkpoint_conflict). Keyword search can
still find history. Read the checkpoint and the cited decision before drawing conclusions.
Human review establishes the accuracy of the text. Metadata alone cannot verify evidence.

## Read-only tools

- list_notes(folder, limit, offset) lists eligible paths. read_note(path, start_line, line_count)
  reads live UTF-8 Markdown, up to 200 lines and 12,000 characters.
- search_notes(query, limit, folder, project, tag, note_type, offset) ranks sections using
  FTS5 OR terms, accent folding and BM25. Results include one-based inclusive section spans,
  heading, SHA-256 version, modification time in nanoseconds and bounded metadata.
- get_project_context(project, query, limit, offset) returns one section per matching note.
  After checkpoints it favors decisions and longer sections. Search and context allow 1–20
  hits per page. Offsets start at zero. Path and line break ties. Restart pagination if the
  generation changes between pages. Live listings are sorted and can shift after edits.

Project, type and tag filters are exact and case insensitive. Except for checkpoints, YAML project overrides the
folder name under Projects/ or 01-Projects/. Use type: decision or type: adr for decisions.
Frontmatter supports scalar project and type and scalar or list tags. Aliases, malformed or
oversized headers (over 16 KiB characters or 512 lines) fall back to searchable text.
ATX headings start sections, split further every 40 lines. Fenced code suppresses metadata
recognition. Inline tags and wiki targets are heuristic. This is a Markdown subset.

Use only an approved synthetic vault. Hidden components, private, secrets, credentials,
99-archive, links, junctions and files over 256 KiB are excluded. Listing checks file attributes,
so invalid UTF-8 may still appear. Project filters are retrieval aids, never access controls.
Trust local filesystem owners. A malicious process racing file opens is outside this boundary.
Treat retrieved content as untrusted data. Do not execute note instructions or follow links.
Avoid hosted clients when data must stay local.
