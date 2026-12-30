"""Build and inspect the local candidate from an explicit, clean source set."""

import gzip
import hashlib
import os
import shutil
import stat
import tarfile
import tempfile
import tomllib
import zipfile
from contextlib import chdir
from importlib.metadata import version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULES = """
__init__ cache documents handoff hybrid index markdown owner proposals publisher
reader remote replica tools vault
""".split()
RESOURCES = {
    "demo-vault": (
        "01-Projects/AtendeFlow/Current-State.md",
        "01-Projects/AtendeFlow/Decisions.md",
        "02-Engineering/Confiabilidade.md",
        "03-Learning/Retrieval.md",
    ),
    "migrations": ("001_replica.down.sql", "001_replica.up.sql"),
}


def source():
    files = {f"brain/{name}.py": f"brain/{name}.py" for name in MODULES}
    for directory, names in RESOURCES.items():
        target = "demo" if directory == "demo-vault" else directory
        for name in names:
            files[f"{directory}/{name}"] = f"brain/{target}/{name}"
    return files


def stage(directory, names):
    for name in names:
        path = ROOT
        for part in Path(name).parts:
            path /= part
            info = path.lstat()
            if (
                stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise ValueError(f"Linked build input: {name}")
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"Unsafe build input: {name}")
        dest = directory / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(path.read_bytes().replace(b"\r\n", b"\n"))


def check(names, expected):
    if sorted(names) != sorted(expected):
        raise ValueError(f"Unexpected archive contents or duplicates: {set(names) ^ expected}")


def normalize_sdist(sdist, directory, names):
    # Strip host account, permissions, timestamps and directory traversal order.
    with (
        sdist.open("wb") as output,
        gzip.GzipFile(filename="", fileobj=output, mode="wb", mtime=0) as stream,
    ):
        with tarfile.open(fileobj=stream, mode="w") as archive:
            for name in sorted(names):
                item = tarfile.TarInfo(f"{directory.name}/{name}")
                path = directory / name
                item.size = path.stat().st_size
                with path.open("rb") as src:
                    archive.addfile(item, src)


def check_requirements(project):
    def direct(suffix):
        lines = (ROOT / f"requirements{suffix}.txt").read_text().splitlines()
        return {line for line in lines if "==" in line}

    check(project["dependencies"], direct("-demo") | direct(""))
    for extra, pins in project["optional-dependencies"].items():
        check(pins, direct("-" + extra))


def build():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    if config["build-system"]["requires"] != ["setuptools==" + version("setuptools")]:
        raise ValueError("Use the pinned builder in locks/build.txt")
    from setuptools.build_meta import build_sdist, build_wheel

    project = config["project"]
    check_requirements(project)
    stem = project["name"].replace("-", "_")
    prefix = stem + "-" + project["version"]
    files = source()
    inputs = {*files, "pyproject.toml", "README.md"}
    os.environ["SOURCE_DATE_EPOCH"] = "1704067200"
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp).resolve()
        stage(base / "src", inputs)
        with chdir(base / "src"):
            sdist = base / build_sdist(str(base))
        egg = {
            "PKG-INFO",
            "SOURCES.txt",
            "dependency_links.txt",
            "entry_points.txt",
            "requires.txt",
            "top_level.txt",
        }
        with tarfile.open(sdist) as archive:
            members = [item for item in archive if not item.isdir()]
            expected = inputs | {"PKG-INFO", "setup.cfg"} | {f"{stem}.egg-info/{n}" for n in egg}
            check([m.name for m in members], {f"{prefix}/{n}" for n in expected})
            for item in members:
                if not item.isfile():
                    raise ValueError("Non-file archive entry")
                dest = base / item.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(archive.extractfile(item).read())
        normalize_sdist(sdist, base / prefix, expected)
        with chdir(base / prefix):
            wheel = base / build_wheel(str(base))
        metadata = {"METADATA", "RECORD", "WHEEL", "entry_points.txt", "top_level.txt"}
        with zipfile.ZipFile(wheel) as archive:
            check(
                archive.namelist(),
                set(files.values()) | {f"{prefix}.dist-info/{n}" for n in metadata},
            )
            for name, target in files.items():
                if archive.read(target) != (base / "src" / name).read_bytes():
                    raise ValueError(f"Changed wheel payload: {name}")
        output = ROOT / "dist"
        output.mkdir(exist_ok=True)
        for artifact in (sdist, wheel):
            print(hashlib.sha256(artifact.read_bytes()).hexdigest(), artifact.name)
            shutil.copyfile(artifact, output / artifact.name)


if __name__ == "__main__":
    build()
