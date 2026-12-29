"""Run with python -m tests.benchmark from the repository root."""

import math
import statistics
import tempfile
import time
from pathlib import Path

from brain.vault import Vault

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp) / "vault"
    root.mkdir()
    for i in range(500):
        (root / f"{i}.md").write_text(
            f"# Decision {i}\nbooking confirmation\n## Dados\nconfirmação {i}", encoding="utf8"
        )
    vault = Vault(root)
    vault.index = root.parent / "bench.db"
    start = time.perf_counter()
    status = vault.status()
    build = round((time.perf_counter() - start) * 1000)
    assert (status["notes"], status["chunks"], status["health"]) == (500, 1000, "ok")
    print(status["chunks"], "chunks, build ms", build)
    samples = []
    for word in ["booking", "confirmacao"] * 5:
        start = time.perf_counter()
        page = vault.search(word)
        elapsed = round((time.perf_counter() - start) * 1000)
        assert len(page["results"]) == 5 and page["has_more"] and page["hashed"] == 0
        expected = "booking confirmation" if word == "booking" else "confirmação"
        assert all(expected in hit["excerpt"] for hit in page["results"])
        assert page["generation"] == status["generation"]
        samples.append(elapsed)
    print(
        "warm ms",
        samples,
        "p50",
        statistics.median(samples),
        "p95",
        sorted(samples)[math.ceil(0.95 * len(samples)) - 1],
    )
