"""One local, version-checked checkpoint for the first turn of a project handoff."""

import argparse
import json
from pathlib import Path

from .vault import Vault


def checkpoint(vault, project):
    page = vault.context(project, limit=1)
    if page["checkpoint_conflict"]:
        raise ValueError("Competing current checkpoints")
    if not page["results"] or not page["results"][0]["checkpoint_utc"]:
        raise ValueError("No current checkpoint")
    hit = page["results"][0]
    note = vault.read(hit["path"], line_count=200)
    if note["version"] != hit["version"]:
        raise ValueError("Checkpoint changed during retrieval. Retry the handoff.")
    if note["truncated"]:
        raise ValueError("Checkpoint exceeds the handoff limit. Use paged read_note.")
    return {key: note[key] for key in ("path", "version", "start_line", "end_line", "text")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project")
    parser.add_argument("--vault", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = checkpoint(Vault(args.vault), args.project)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()
