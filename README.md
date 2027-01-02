# Memora

Memora lets an AI assistant pick up a project from your Markdown notes. Search decisions, check the source and resume from a reviewed checkpoint. Notes stay editable in Obsidian and Memora reads them locally.

## Try it for free

With Git and Python 3.11 or 3.12 (including venv and pip), run these commands in a terminal. Use `python3` if that's the name of your Python command.

```sh
git clone https://github.com/KaiqueFj/Memora-mcp.git
cd Memora-mcp
python demo.py
```

The first run creates an isolated environment under `build/` and checks the PyYAML wheel against the bundled hashes. After that you can run it offline. No AI account, Obsidian, Docker or personal vault required.

You’ll see an example from AtendeFlow, a fictional booking project.

```text
What happens when an old booking confirmation arrives?
Top keyword match for 'stale confirmation':

... When an old confirmation arrives after a replacement proposal, reject it as stale.
A replay of the valid confirmation must resolve to the same appointment identifier.
The fictional regression case is called AMBER-ORCHID-731.
Source: 01-Projects/AtendeFlow/Decisions.md (lines 5-11)
```

Try `observability` to find what the team decided to log. Type `/checkpoint` to see the open issue and next step, then `/quit` to leave. The playground searches the bundled notes by keyword and quotes matching passages. You can [inspect the source](demo-vault/01-Projects/AtendeFlow/Decisions.md) or open `demo-vault` in Obsidian.

## Connect an MCP client

[Build and install the local candidate](docs/technical-notes.md#install-the-local-candidate) for a standalone `memora-mcp` command. The guide covers Windows and Linux, offline installation and a four-tool smoke test on fictional notes. Nothing has been published to a registry.

[Set up Codex, Claude Code, Gemini CLI or Grok Build](docs/technical-notes.md#local-mcp-clients) with the same local server and fictional notes. You can check the tools for free before starting a model session.

**Let your AI help with setup.** Copy the [Memora setup prompt](docs/technical-notes.md#copy-and-paste-memora-instructions) into a compatible assistant or use it as persistent project instructions after connecting. It guides installation, connection verification, project retrieval and checkpoint proposals. A prompt alone cannot grant MCP access.

You can also [search selected PDFs and Word documents offline](docs/technical-notes.md#local-pdf-and-docx) and check the cited page or paragraph.

### Optional AI demo with Codex

With a signed-in Codex CLI and PowerShell on Windows, run these commands from the repository. This step sends fictional context to Codex and uses your account allowance.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip --isolated install --only-binary=:all: --require-hashes -r locks/local.txt
.\run-demo.ps1 -Codex
```

For a [fresh chat handoff](docs/technical-notes.md#local-handoff-for-a-fresh-session), preview a checkpoint locally and use MCP for follow-up questions. See the [technical notes](docs/technical-notes.md) for indexing, read-only tools and the optional PostgreSQL replica.

Compare a proposed checkpoint with the original in the [local review window or CLI](docs/technical-notes.md#review-a-local-checkpoint-proposal). Only the owner should run these commands. The four MCP tools remain read-only.

### That's all folks :D
