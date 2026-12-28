"""Read-only Obsidian vault access. No network, mutation or arbitrary file reads."""
from __future__ import annotations

import hashlib
import os
from . import index
import stat
from pathlib import Path, PureWindowsPath, PurePosixPath

MAX_FILE_BYTES = 256 * 1024
EXCLUDED = {"private", "secrets", "credentials", "99-archive"}



class Vault:
    def __init__(self, root: Path):
        if self._is_link(root):
            raise ValueError("Linked vault root")
        self.root = root.resolve(strict=True)
        self.index = index.location(self.root)
        if not self.root.is_dir():
            raise ValueError("Vault root must be a directory")

    @staticmethod
    def _parts(relative: str) -> tuple[str, ...]:
        if not relative or "\\" in relative or ":" in relative or "\x00" in relative:
            raise ValueError("Use a relative vault path with forward slashes")
        p = PurePosixPath(relative)
        parts = relative.split("/")
        if p.is_absolute() or any(
            not s or s.endswith((" ", ".")) or PureWindowsPath(s).is_reserved() or s in {".", ".."} or s.startswith(".") or s.casefold() in EXCLUDED
            for s in parts
        ):
            raise ValueError("Path is outside the permitted vault scope")
        return tuple(parts)

    @staticmethod
    def _is_link(path: Path) -> bool:
        info = path.lstat()
        return stat.S_ISLNK(info.st_mode) or bool(
            getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        )

    def _resolve(self, relative: str, *, directory: bool = False) -> Path:
        if self._is_link(self.root):
            raise ValueError("Linked vault root")
        parts = self._parts(relative)
        current = self.root
        for part in parts:
            current = current / part
            if self._is_link(current):
                raise ValueError("Links and junctions are not allowed")
        resolved = current.resolve(strict=True)
        if not resolved.is_relative_to(self.root):
            raise ValueError("Path is outside the permitted vault")
        self._parts(resolved.relative_to(self.root).as_posix())
        if directory:
            if not resolved.is_dir():
                raise ValueError("Not a directory")
        elif not resolved.is_file() or resolved.suffix.casefold() != ".md":
            raise ValueError("Only Markdown notes are supported")
        return resolved

    def _read(self, relative: str) -> tuple[str, str, int]:
        path = self._resolve(relative)
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if info.st_nlink != 1:
                raise ValueError("Hard links are not allowed")
            data = stream.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise ValueError("Note exceeds the supported size")
        return data.decode("utf-8-sig"), hashlib.sha256(data).hexdigest(), info.st_mtime_ns

    def paths(self, folder: str = "") -> list[str]:
        if self._is_link(self.root):
            raise ValueError("Linked vault root")
        base = self._resolve(folder, directory=True) if folder else self.root
        found = []
        for parent, dirs, files in os.walk(base, followlinks=False):
            parent_path = Path(parent)
            safe_dirs = []
            for name in sorted(dirs):
                child = parent_path / name
                try:
                    self._parts(child.relative_to(self.root).as_posix())
                    if not self._is_link(child):
                        safe_dirs.append(name)
                except (ValueError, OSError):
                    continue
            dirs[:] = safe_dirs
            for name in sorted(files):
                if not name.casefold().endswith(".md"):
                    continue
                relative = (parent_path / name).relative_to(self.root).as_posix()
                try:
                    self._parts(relative)
                    info = (parent_path / name).lstat()
                    if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                            and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                            and info.st_size <= MAX_FILE_BYTES):
                        found.append(relative)
                except (ValueError, OSError):
                    continue
        return sorted(found)

    def read(self, relative: str, start_line: int = 1, line_count: int = 80) -> dict:
        if start_line < 1 or not 1 <= line_count <= 200:
            raise ValueError("Invalid line range")
        text, checksum, _ = self._read(relative)
        lines = text.splitlines()
        start = start_line - 1
        end = min(start + line_count, len(lines))
        if start > len(lines):
            raise ValueError("Start line exceeds note length")
        body = "\n".join(lines[start:end])
        # Return a bounded response, and state that the requested page was clipped.
        clipped = len(body) > 12000
        return {"path": relative, "version": checksum, "start_line": start_line,
                "end_line": end, "total_lines": len(lines), "text": body[:12000],
                "truncated": clipped or end < len(lines)}


    def search(self, query: str, limit=5, folder="", **filters):
        return index.run(self, query=query, limit=limit, folder=folder, **filters)

    def context(self, project: str, query="", limit=5, offset=0):
        if not project.strip():
            raise ValueError("Project required")
        return self.search(query, limit, project=project, offset=offset, context=True)

    def status(self, rebuild=False):
        return index.run(self, rebuild=rebuild)
