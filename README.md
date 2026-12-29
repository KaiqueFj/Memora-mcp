# Memora

Memora connects your Obsidian vault to AI assistants through MCP. The idea is simple: keep your knowledge in one place and let your coding assistant find the context it needs without having to explain everything again.

## Technologies used

- Python
- SQLite (FTS5)
- Model Context Protocol (MCP)
- Obsidian

## Features

- Search and read notes directly from an Obsidian vault
- Retrieve project decisions and technical context
- Filter notes by project, type and tags
- Refresh changed notes and periodically recheck file contents
- Resume a project from a reviewed [Markdown checkpoint](docs/technical-notes.md#project-checkpoints)
- Return relevant passages with their original sources
- Run locally with read-only access to notes

## How to install?

With Python 3.11+ installed, open a terminal in the cloned repository and run the following commands in PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## How to use?

Open `demo-vault` as a separate vault in Obsidian and try the integration with Codex:

```powershell
.\run-demo.ps1 -Codex
```

The demo uses fictional notes, so you can explore the project without connecting your personal vault.

For more details on the index, configuration and limitations, check the [technical notes](docs/technical-notes.md).

Try the optional [local PostgreSQL and HTTP MCP demo](docs/technical-notes.md#remote-read-replica-synthetic-development-only) with synthetic notes.

### That's all folks :D
