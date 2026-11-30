"""Explicit local chunk encoding into a NEW independent numeric index."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from analysis.local_embeddings import LocalEncoder
from lake import chunk_index, vector_index


def rebuild(db: Path, output: Path, encoder: LocalEncoder) -> dict:
    """Snapshot at most 20000 current chunks; source DB is never written."""
    if output.exists():
        raise ValueError("use a new vector index output path")
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        if not chunk_index.index_available(conn):
            raise ValueError("explicit chunk rebuild required before vector encoding")
        chunks = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM evidence_chunks_v1 ORDER BY chunk_id LIMIT ?",
                (vector_index.MAX_VECTORS + 1,),
            )
        ]
    if not 1 <= len(chunks) <= vector_index.MAX_VECTORS:
        raise ValueError("vector rebuild requires 1..20000 chunks")
    if any(len(c["text"]) > 400 for c in chunks):
        raise ValueError(
            "semantic chunks must be at most 400 characters; rebuild chunks explicitly"
        )
    vectors = []
    for start in range(0, len(chunks), 256):
        vectors.extend(encoder.encode([c["text"] for c in chunks[start : start + 256]]))
    # Any concurrent source update is safe: query joins current chunk identity,
    # rather than trusting this build's previously captured source state.
    return vector_index.write_index(
        output, chunks, vectors, model_identity=encoder.identity
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--encoder-python", type=Path)
    args = parser.parse_args()
    result = rebuild(
        args.db, args.output, LocalEncoder(args.model_dir, python=args.encoder_python)
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
