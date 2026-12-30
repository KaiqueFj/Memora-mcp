"""Local stdio MCP entry point. Defaults to the synthetic demo vault."""

from pathlib import Path

from brain.tools import main

if __name__ == "__main__":
    main(Path(__file__).parent / "demo-vault")
