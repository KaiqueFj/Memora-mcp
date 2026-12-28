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
A new search immediately reads the latest Markdown contents. No API keys or hosted services required for the server itself.

## Local index

Run these commands from the project directory. The benchmark uses a separate temporary vault.

```powershell
$env:BRAIN_VAULT = "$PWD/demo-vault"
.venv/Scripts/python server.py status
.venv/Scripts/python server.py rebuild
.venv/Scripts/python -m tests.benchmark
.venv/Scripts/python server.py
```

The last command serves stdio. Use absolute paths for the interpreter and server in clients.
Status reconciles changes and runs SQLite quick_check. Rebuild recreates tables in one transaction.
Interrupted transactions roll back on close or next open. For physical corruption stop all clients,
move the affected database and journal aside together, then rebuild.

The cache under %LOCALAPPDATA%/SecondBrain (fallback ~/.cache/SecondBrain) is keyed by the
canonical vault path. It holds plaintext excerpts and metadata, potentially including deleted
content in free pages. Protect the directory like the vault. Use a trusted private cache location.
Each search or context request scans all eligible files and hashes bytes before updating only
changed notes. SQLite serializes refreshes with a 60-second lock timeout. No watcher or daemon.
Filesystem edits during a scan may require another request. Verify the version with read_note.

## Read-only tools

- list_notes(folder, limit, offset) lists eligible paths. read_note(path, start_line, line_count)
  reads live UTF-8 Markdown, up to 200 lines and 12,000 characters.
- search_notes(query, limit, folder, project, tag, note_type, offset) ranks sections using
  FTS5 OR terms, accent folding and BM25. Results include one-based inclusive section spans,
  heading, SHA-256 version, modification time in nanoseconds and bounded metadata.
- get_project_context(project, query, limit, offset) returns one section per matching note.
  Without a query it prioritizes decisions and longer sections. Search and context allow 1ÔÇô20
  hits per page. Offsets start at zero. Pagination can shift after edits.

Project, type and tag filters are exact and case insensitive. YAML project overrides the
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
