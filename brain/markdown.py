"""Extract a bounded subset of Obsidian metadata without executing YAML tags."""
import re
from datetime import datetime, timezone
from pathlib import PurePosixPath

import yaml


def fields(lines):
    if not lines or lines[0].strip() != "---":
        return {}, 0
    for end in range(1, min(len(lines), 513)):
        if lines[end].rstrip() in ("---", "..."):
            raw = "\n".join(lines[1:end])
            if len(raw) > 16384:
                break
            try:
                if any(isinstance(token, yaml.tokens.AliasToken) for token in yaml.scan(raw)):
                    break
                obj = yaml.load(raw, Loader=yaml.BaseLoader)
                if isinstance(obj, dict):
                    return obj, end + 1
            except (yaml.YAMLError, RecursionError, ValueError):
                pass
            break
    return {}, 0


def _checkpoint(data):
    # A checkpoint is eligible for project context only with explicit, matching
    # scope and a v1 UTC timestamp. Historical notes remain searchable by path.
    timestamp = data.get("timestamp")
    if (data.get("type") != "checkpoint" or data.get("schema") != "memora-checkpoint/v1"
            or data.get("status") != "current" or not isinstance(timestamp, str)):
        return ""
    try:
        parsed = datetime.fromisoformat(timestamp)
    except ValueError:
        return ""
    if parsed.tzinfo != timezone.utc:
        return ""
    return parsed.isoformat()


def parse(path, text):
    lines = text.splitlines()
    data, skip = fields(lines)
    parts = PurePosixPath(path).parts
    fallback = parts[1] if len(parts) > 2 and parts[0].lower() in ("projects", "01-projects") else ""
    project = data.get("project") or fallback
    kind = data.get("type", "")
    checkpoint = ""
    if isinstance(kind, str) and kind.casefold() == "checkpoint":
        if fallback and data.get("project") == fallback:
            checkpoint = _checkpoint(data)
        else:
            project = ""  # A conflicting declaration must not cross project filters.
    raw = data.get("tags", [])
    if isinstance(raw, str):
        raw = re.split(r"[,\s]+", raw)
    tags = {t.lstrip("#").casefold() for t in raw if isinstance(t, str)} if isinstance(raw, list) else set()
    links = set()
    sections = []
    heading = fence = ""
    start = 0
    for i, line in enumerate(lines):
        if i < skip:
            continue
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence:
            if marker and line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
            continue
        if marker:
            fence = marker[1]
            continue
        title = re.match(r"^ {0,3}#{1,6}\s+(.+)", line)
        if title:
            if i > start:
                sections.append((start, i, heading))
            start, heading = i, title[1].strip()
        tags.update(t.casefold() for t in re.findall(r"(?<![\w#])#([\w/-]+)", line))
        links.update(re.findall(r"\[\[([^\]|\n]+)(?:\|[^\]]*)?\]\]", line))
    sections.append((start, len(lines), heading))
    chunks = [(i + 1, min(i + 40, end), h, "\n".join(lines[i:min(i + 40, end)]))
              for a, end, h in sections for i in range(a, end, 40)]
    return (project.casefold() if isinstance(project, str) else "",
            kind.casefold() if isinstance(kind, str) else "",
            sorted(tags), sorted(links), chunks, checkpoint)
