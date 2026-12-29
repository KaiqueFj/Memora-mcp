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
    # Invalid frontmatter stays searchable, but never admit a recognizable
    # checkpoint as an ordinary note in context. Stop at the header boundary.
    for line in lines[1:513]:
        if line.rstrip() in ("---", "..."):
            break
        if re.match(
            r"""^\s*["']?(?:type["']?\s*:\s*["']?checkpoint\b|schema["']?\s*:\s*["']?memora-checkpoint\b)""",
            line,
            re.I,
        ):
            return {"type": "checkpoint"}, 0
    return {}, 0


def _checkpoint(data):
    # A checkpoint is eligible for project context only with explicit, matching
    # scope and a v1 UTC timestamp. Historical notes remain searchable by path.
    timestamp = data.get("timestamp")
    if (
        data.get("type") != "checkpoint"
        or data.get("schema") != "memora-checkpoint/v1"
        or data.get("status") != "current"
        or not isinstance(timestamp, str)
    ):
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
    fallback = (
        parts[1] if len(parts) > 2 and parts[0].lower() in ("projects", "01-projects") else ""
    )
    project = data.get("project") or fallback
    kind = data.get("type", "")
    checkpoint = ""
    if (isinstance(kind, str) and kind.strip().casefold() == "checkpoint") or str(
        data.get("schema", "")
    ).casefold().startswith("memora-checkpoint/"):
        kind = "checkpoint"
        if fallback and data.get("project") == fallback:
            checkpoint = _checkpoint(data)
        elif data.get("project"):
            project = ""  # A conflicting declaration must not cross project filters.
    raw = data.get("tags", [])
    if isinstance(raw, str):
        raw = re.split(r"[,\s]+", raw)
    tags = (
        {t.lstrip("#").casefold() for t in raw if isinstance(t, str)}
        if isinstance(raw, list)
        else set()
    )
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
        links.update(re.findall(r"\[\[([^\[\]|]+)(?:\|[^\[\]]*)?\]\]", line))
    sections.append((start, len(lines), heading))
    chunks = [
        (i + 1, min(i + 40, end), h, "\n".join(lines[i : min(i + 40, end)]))
        for a, end, h in sections
        for i in range(a, end, 40)
    ]
    return (
        project.casefold() if isinstance(project, str) else "",
        kind.casefold() if isinstance(kind, str) else "",
        sorted(tags),
        sorted(links),
        chunks,
        checkpoint,
    )


def search_terms(query, context, project, tag, note_type):
    if any(len(x) > 300 for x in (query or "", project, tag, note_type)) or (
        tag and not tag.lstrip("#").strip()
    ):
        raise ValueError("Invalid query or filter")
    terms = re.findall(r"[^\W_]+", query or "")[:24]
    if query is not None and not terms and (not context or query):
        raise ValueError("Provide at least one search term")
    # Only a standalone ASCII ticket key changes the usual natural-language OR.
    key = (query or "").strip()
    return terms, key if re.fullmatch(r"[A-Za-z]+(?:-[A-Za-z]+)*-[0-9]+", key) else ""


def excerpt(identity, text, checksum, start_line, line_count, char_offset=0):
    lines = text.splitlines()
    if not 1 <= start_line <= max(1, len(lines)) or not 1 <= line_count <= 200:
        raise ValueError("Invalid line range")
    start = start_line - 1
    if char_offset and (not lines or not 0 < char_offset < len(lines[start])):
        raise ValueError("Invalid character offset")
    # Prefer complete lines. Split only when the very first line cannot fit.
    page = lines[start : start + line_count]
    if page:
        page[0] = page[0][char_offset:]
    used = 0
    end = start
    next_offset = 0
    for line in page:
        if used + len(line) > 12000:
            if end == start:
                next_offset = char_offset + 12000
                end += 1
            break
        used += len(line) + 1
        end += 1
    next_line = start_line if next_offset else end + 1 if end < len(lines) else None
    return {
        **identity,
        "version": checksum,
        "start_line": start_line if lines else 0,
        "end_line": end,
        "total_lines": len(lines),
        "text": "\n".join(page[: end - start])[:12000],
        "truncated": next_line is not None,
        "char_offset": char_offset,
        "next_line": next_line,
        "next_char_offset": next_offset,
    }


def citation(
    identity, first, last, heading, text, version, modified, project, kind, tags, links, checkpoint
):
    return dict(
        **identity,
        checkpoint_utc=checkpoint or None,
        start_line=first,
        end_line=last,
        heading=heading[:512],
        excerpt=text[:1200],
        version=version,
        modified_ns=str(modified),
        project=project[:256],
        note_type=kind[:128],
        tags=[x[:128] for x in tags[:16]],
        links=[x[:256] for x in links[:12]],
    )
