"""Read-only Obsidian vault access. No network, mutation or arbitrary file reads."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path, PurePosixPath, PureWindowsPath

from . import documents as formats
from . import index
from .markdown import excerpt

MAX_FILE_BYTES = 256 * 1024
EXCLUDED = {"private", "secrets", "credentials", "99-archive"}

if os.name == "nt":
    # On Windows st_ctime is creation time. FileBasicInfo also has the NTFS
    # change time, which normally advances even when mtime is restored.
    import ctypes
    from ctypes import wintypes

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _open = _kernel.CreateFileW
    _open.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _open.restype = wintypes.HANDLE
    _basic = _kernel.GetFileInformationByHandleEx
    _basic.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _close = _kernel.CloseHandle
    _close.argtypes = [wintypes.HANDLE]


def _stamp(path, info):
    change = info.st_ctime_ns
    if os.name == "nt":
        # READ_ATTRIBUTES, share read/write/delete, OPEN_EXISTING, OPEN_REPARSE_POINT
        handle = _open(str(path), 0x80, 7, None, 3, 0x00200000, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            basic = (ctypes.c_longlong * 5)()
            if not _basic(handle, 0, basic, ctypes.sizeof(basic)):
                raise ctypes.WinError(ctypes.get_last_error())
            change = basic[3]
        finally:
            _close(handle)
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{change}"


class HiddenPath(ValueError):
    """A Windows hidden attribute below the vault root excludes this path."""


class Vault:
    def __init__(self, root: Path, *, documents=()):
        self._check_path(root, root=True)
        self.root = root.resolve(strict=True)
        self.vault_id = hashlib.sha256(str(self.root).encode()).hexdigest()
        if not isinstance(documents, (list, tuple)) or len(documents) > 6:
            raise ValueError("Select up to six exact project document paths")
        for path in documents:
            if not isinstance(path, str) or not path.isprintable() or len(path.encode()) > 512:
                raise ValueError("Invalid document path")
            parts = self._parts(path)
            if (
                len(parts) < 3
                or parts[0].casefold() not in ("projects", "01-projects")
                or not path.casefold().endswith((".pdf", ".docx"))
                or parts[-1].startswith("~$")
                or any(c in path for c in "*?[]")
            ):
                raise ValueError("Select exact PDF or DOCX files under a project")
        self.documents = frozenset(documents)
        if any(path.casefold().endswith(".pdf") for path in self.documents):
            formats.check_pdf()
        self.index = index.location(self.vault_id + ("-documents-v1" if self.documents else ""))
        self.hybrid = None
        if not self.root.is_dir():
            raise ValueError("Vault root must be a directory")

    @staticmethod
    def _parts(relative: str) -> tuple[str, ...]:
        if not relative or "\\" in relative or ":" in relative or "\x00" in relative:
            raise ValueError("Use a relative vault path with forward slashes")
        p = PurePosixPath(relative)
        parts = relative.split("/")
        if p.is_absolute() or any(
            not s
            or s.endswith((" ", "."))
            or PureWindowsPath(s).is_reserved()
            or s in {".", ".."}
            or s.startswith(".")
            or s.casefold() in EXCLUDED
            or s.split(".", 1)[0].casefold() in {"private", "credentials", "secrets"}
            for s in parts
        ):
            raise ValueError("Path is outside the permitted vault scope")
        return tuple(parts)

    @staticmethod
    def _hidden(path, info):
        return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_HIDDEN)

    @classmethod
    def _check_path(cls, path, *, root=False):
        info = path.lstat()
        if (
            stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("Links and junctions are not allowed")
        if cls._hidden(path, info):
            if root:
                raise ValueError("Hidden vault root")
            raise HiddenPath("Hidden path")
        return info

    def _resolve(self, relative: str, *, directory: bool = False) -> Path:
        self._check_path(self.root, root=True)
        parts = self._parts(relative)
        current = self.root
        for part in parts:
            current = current / part
            self._check_path(current)
        resolved = current.resolve(strict=True)
        if not resolved.is_relative_to(self.root):
            raise ValueError("Path is outside the permitted vault")
        self._parts(resolved.relative_to(self.root).as_posix())
        if directory:
            if not resolved.is_dir():
                raise ValueError("Not a directory")
        elif not resolved.is_file() or (
            resolved.suffix.casefold() != ".md"
            and (
                relative not in self.documents
                or resolved.relative_to(self.root).as_posix() != relative
            )
        ):
            raise ValueError("Only Markdown and selected project documents are supported")
        return resolved

    def _read(self, relative: str) -> tuple[str | bytes, str, int]:
        path = self._resolve(relative)
        maximum = formats.MAX_FILE if relative in self.documents else MAX_FILE_BYTES
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if info.st_nlink != 1:
                raise ValueError("Hard links are not allowed")
            data = stream.read(maximum + 1)
        if len(data) > maximum:
            raise ValueError("Note exceeds the supported size")
        content = data if relative in self.documents else data.decode("utf-8-sig")
        return content, hashlib.sha256(data).hexdigest(), info.st_mtime_ns

    def manifest(self, folder: str = "") -> dict[str, str]:
        self._check_path(self.root, root=True)
        try:
            base = self._resolve(folder, directory=True) if folder else self.root
        except FileNotFoundError:
            return {}
        found = {}
        for parent, dirs, files in os.walk(base, followlinks=False):
            parent_path = Path(parent)
            safe_dirs = []
            for name in sorted(dirs):
                child = parent_path / name
                try:
                    self._parts(child.relative_to(self.root).as_posix())
                    self._check_path(child)
                    safe_dirs.append(name)
                except (ValueError, OSError):
                    continue
            dirs[:] = safe_dirs
            for name in sorted(files):
                markdown = name.casefold().endswith(".md")
                if not markdown and not self.documents:
                    continue
                relative = (parent_path / name).relative_to(self.root).as_posix()
                if not markdown and relative not in self.documents:
                    continue
                try:
                    self._parts(relative)
                    info = self._check_path(parent_path / name)
                    if (
                        stat.S_ISREG(info.st_mode)
                        and info.st_nlink == 1
                        and info.st_size <= (MAX_FILE_BYTES if markdown else formats.MAX_FILE)
                    ):
                        try:
                            found[relative] = _stamp(parent_path / name, info)
                        except OSError:
                            # No reliable change metadata. Require a bounded read.
                            found[relative] = ""
                except (ValueError, OSError):
                    continue
        return found

    def paths(self, folder: str = "") -> list[str]:
        manifest = self.manifest(folder)
        if self.documents:
            available = index.document_units(self)["paths"]
            return sorted((manifest.keys() - self.documents) | (manifest.keys() & available))
        return sorted(manifest)

    def identity(self, path: str) -> dict:
        return dict(workspace_id="local", vault_id=self.vault_id, path=path)

    def read(
        self,
        relative: str,
        start_line: int = 1,
        line_count: int = 80,
        char_offset: int = 0,
        *,
        page: int | None = None,
        paragraph: int | None = None,
    ) -> dict:
        if relative in self.documents:
            pdf = relative.casefold().endswith(".pdf")
            number, other = (page, paragraph) if pdf else (paragraph, page)
            if (
                type(number) is not int
                or not 1 <= number <= (formats.MAX_PAGES if pdf else formats.MAX_PARAGRAPHS)
                or other is not None
                or start_line != 1
                or line_count != 80
            ):
                raise ValueError("Specify only a PDF page or DOCX paragraph, starting at 1")
            return index.document_units(self, relative, number, char_offset)
        if page is not None or paragraph is not None or not relative.casefold().endswith(".md"):
            raise ValueError("Document is not selected")
        if start_line < 1 or not 1 <= line_count <= 200:
            raise ValueError("Invalid line range")
        text, checksum, _ = self._read(relative)
        return excerpt(self.identity(relative), text, checksum, start_line, line_count, char_offset)

    def listing(self, folder, limit, offset):
        if not 0 <= offset <= 1000000 or not 1 <= limit <= 100:
            raise ValueError("Limit must be between 1 and 100")
        paths = self.paths(folder)
        return {
            "paths": paths[offset : offset + limit],
            "total": len(paths),
            "truncated": len(paths) > offset + limit,
        }

    def search(self, query: str, limit=5, folder="", **filters):
        return index.run(self, query=query, limit=limit, folder=folder, **filters)

    def context(self, project: str, query="", limit=5, offset=0):
        if not project.strip():
            raise ValueError("Project required")
        return self.search(query, limit, project=project, offset=offset, context=True)

    def status(self, rebuild=False, *, refresh=False):
        return index.run(self, rebuild=rebuild, force=refresh)
