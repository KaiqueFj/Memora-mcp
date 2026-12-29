"""Read-only Obsidian vault access. No network, mutation or arbitrary file reads."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path, PurePosixPath, PureWindowsPath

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
    def __init__(self, root: Path):
        self._check_path(root, root=True)
        self.root = root.resolve(strict=True)
        self.vault_id = hashlib.sha256(str(self.root).encode()).hexdigest()
        self.index = index.location(self.vault_id)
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
                if not name.casefold().endswith(".md"):
                    continue
                relative = (parent_path / name).relative_to(self.root).as_posix()
                try:
                    self._parts(relative)
                    info = self._check_path(parent_path / name)
                    if (
                        stat.S_ISREG(info.st_mode)
                        and info.st_nlink == 1
                        and info.st_size <= MAX_FILE_BYTES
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
        return sorted(self.manifest(folder))

    def identity(self, path: str) -> dict:
        return dict(workspace_id="local", vault_id=self.vault_id, path=path)

    def read(
        self, relative: str, start_line: int = 1, line_count: int = 80, char_offset: int = 0
    ) -> dict:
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
