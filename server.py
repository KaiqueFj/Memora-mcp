"""Local stdio MCP entry point. Defaults to the synthetic demo vault."""

import json
import os
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from brain.tools import INSTRUCTIONS, register
from brain.vault import Vault

root = Path(os.environ.get("BRAIN_VAULT", str(Path(__file__).parent / "demo-vault")))
vault = Vault(root, documents=json.loads(os.environ.get("MEMORA_DOCUMENTS", "[]")))
if vault.documents and os.environ.get("MEMORA_E5_DIR"):
    raise ValueError("Document retrieval requires keyword mode. Unset MEMORA_E5_DIR.")
mcp = FastMCP("obsidian-second-brain", instructions=INSTRUCTIONS)
register(mcp, vault)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command", nargs="?", choices=["serve", "status", "refresh", "rebuild"], default="serve"
    )
    command = parser.parse_args().command
    if command == "serve":
        if directory := os.environ.get("MEMORA_E5_DIR"):
            from brain.hybrid import load

            vault.hybrid = load(directory)
        mcp.run(transport="stdio")
    else:
        print(json.dumps(vault.status(rebuild=command == "rebuild", refresh=command == "refresh")))
