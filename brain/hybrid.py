"""Optional offline retrieval for small, explicitly scoped local projects."""

from hashlib import sha256
from pathlib import Path


def _verified(directory, name, size, digest):
    path = Path(directory) / name
    if path.is_file() and path.stat().st_size == size:
        with path.open("rb") as stream:
            data = stream.read(size + 1)
        if len(data) == size and sha256(data).hexdigest() == digest:
            return data
    raise ValueError(f"Missing or unverified E5 artifact: {name}")


def load(directory):
    tokenizer = _verified(
        directory,
        "tokenizer.json",
        17082730,
        "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39",
    )
    weights = _verified(
        directory,
        "model_qint8_avx512_vnni.onnx",
        118346824,
        "dd476dd0c2514e9b9be83aeb3853fac0763e0bdf4a71645407587d77c48a2d88",
    )
    import numpy as np
    import onnxruntime as ort
    from tokenizers import Tokenizer

    tok = Tokenizer.from_buffer(tokenizer)
    tok.enable_truncation(max_length=512)
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    model = ort.InferenceSession(weights, options, providers=["CPUExecutionProvider"])

    def encode(text):
        x = np.array([tok.encode(text).ids], dtype=np.int64)
        output = model.run(
            None, dict(input_ids=x, attention_mask=np.ones_like(x), token_type_ids=np.zeros_like(x))
        )[0]
        vector = output[0].mean(0)
        return vector / np.linalg.norm(vector)

    return Hybrid(encode)


class Hybrid:
    """One in-memory project, accessed under the vault index lock."""

    def __init__(self, encode):
        self.encode = encode
        self.vectors = {}

    def best(self, vault, db, project, query, hits):
        rows = db.execute(
            """SELECT n.path, first, last, heading, substr(body,1,1201), version,
            modified, project, kind, tags, links, checkpoint FROM chunks JOIN notes n ON chunks.path=n.path
            WHERE project=? AND kind!='checkpoint' ORDER BY n.path, first LIMIT 65""",
            (project,),
        ).fetchall()
        if not 2 <= len(rows) <= 64 or any(len(row[4]) > 1200 for row in rows):
            self.vectors.clear()
            return None
        vectors = {}
        scores = []
        try:
            q = self.encode("query: " + query)
            for row in rows:
                path, first, _, _, body, version = row[:6]
                key = vault.vault_id, project, path, first, version
                vector = self.vectors.get(key)
                if vector is None:
                    vector = self.encode("passage: " + body)
                vectors[key] = vector
                scores.append((float(q @ vector), row))
        except Exception:
            # Native inference errors must not interrupt lexical retrieval or log note data.
            self.vectors.clear()
            return None
        self.vectors = vectors
        scores.sort(key=lambda pair: pair[0], reverse=True)
        score, row = scores[0]
        if not (score >= 0.835 and score - scores[1][0] >= 0.015):
            return None
        path, first, last, _, body, version = row[:6]
        if any((h["path"], h["start_line"]) == (path, first) for h in hits):
            return None
        try:
            source = vault.read(path, first, last - first + 1)
        except (OSError, ValueError):
            return None
        if source["version"] == version and source["text"] == body:
            return row
        return None
