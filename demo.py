"""Run the fictional AtendeFlow playground with only Memora's Markdown dependency."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROJECT = "AtendeFlow"
HELP = "Search by keyword (try 'replay' or 'observability'), /checkpoint or /quit."


def launch():
    if sys.version_info < (3, 11):
        sys.exit("Use Python 3.11 or newer to run python demo.py.")
    env = ROOT / "build" / f"demo-{sys.version_info.major}.{sys.version_info.minor}"
    python = env / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    if Path(sys.prefix).resolve() != env.resolve():
        if "--prepared" in sys.argv:
            sys.exit("Could not activate the demo environment. Check Python venv support.")
        if not python.is_file() or not (env / "pyvenv.cfg").is_file():
            print("Preparing a local demo environment...", flush=True)
            subprocess.run([sys.executable, "-m", "venv", env], check=True)
        return subprocess.call([python, "-E", "-X", "utf8", "-B", __file__, "--prepared"])

    from importlib.metadata import PackageNotFoundError, version

    requirements = ROOT / "requirements-demo.txt"
    try:
        ready = requirements.read_text().strip() == "PyYAML==" + version("PyYAML")
    except PackageNotFoundError:
        ready = False
    if not ready:
        from importlib.util import find_spec

        if find_spec("pip") is None:
            subprocess.run([sys.executable, "-m", "ensurepip"], check=True)
        print("Installing PyYAML for the demo...", flush=True)
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "--isolated",
                "install",
                "--only-binary=:all:",
                "--require-hashes",
                "--index-url=https://pypi.org/simple",
                "--disable-pip-version-check",
                "--quiet",
                "-r",
                ROOT / "locks" / "demo.txt",
            ],
            check=True,
        )

    from brain.vault import Vault

    play(Vault(ROOT / "demo-vault"))


def show(hit, field):
    print()
    print(hit[field].strip())
    print(f"Source: {hit['path']} (lines {hit['start_line']}-{hit['end_line']})")


def play(vault):
    from brain.handoff import checkpoint

    print("Memora | AtendeFlow | fictional project")
    print("What happens when an old booking confirmation arrives?")
    print("Top keyword match for 'stale confirmation':")
    query = "stale confirmation"
    limit = 1
    while True:
        try:
            if query == "/checkpoint":
                show(checkpoint(vault, PROJECT), "text")
            elif query == "/quit":
                return
            elif query and not query.startswith("/"):
                hits = vault.search(query, project=PROJECT, limit=limit)["results"]
                for hit in hits:
                    show(hit, "excerpt")
                if not hits:
                    print("No matches in AtendeFlow.")
        except ValueError as exc:
            print(exc)
        print("\n" + HELP)
        try:
            query = input("> ").strip()
        except EOFError:
            return
        limit = 3


if __name__ == "__main__":
    try:
        sys.exit(launch())
    except subprocess.CalledProcessError:
        sys.exit("Setup failed. Check Python venv and pip support and internet access, then retry.")
    except KeyboardInterrupt:
        print()
