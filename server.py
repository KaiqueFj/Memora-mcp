"""Local stdio MCP entry point. Defaults to the synthetic demo vault."""

import os
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from brain.tools import INSTRUCTIONS, register
from brain.vault import Vault

root = Path(os.environ.get("BRAIN_VAULT", str(Path(__file__).parent / "demo-vault")))
vault = Vault(root)
mcp = FastMCP("obsidian-second-brain", instructions=INSTRUCTIONS)
register(mcp, vault)


if __name__ == "__main__":
    import argparse
    import json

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
