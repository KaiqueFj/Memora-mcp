"""Run with python -m tests.benchmark from the repository root."""
import statistics
import tempfile
import time
from pathlib import Path

from brain.vault import Vault

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    root.mkdir()
    for i in range(500):
        (root / f"{i}.md").write_text(f"# Decision {i}\nbooking confirmation\n## Dados\nconfirmação {i}", encoding="utf8")
    vault = Vault(root)
    vault.index = root.parent / "bench.db"
    start = time.perf_counter()
    print(vault.status()["chunks"], "chunks, build ms", round((time.perf_counter()-start)*1000))
    samples = []
    for word in ["booking", "confirmacao"] * 5:
        start = time.perf_counter()
        assert len(vault.search(word)["results"]) == 5
        samples.append(round((time.perf_counter()-start)*1000))
    print("warm ms", samples, "median", statistics.median(samples))
