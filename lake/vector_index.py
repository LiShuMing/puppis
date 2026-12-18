"""Version-bound numeric vectors; this module never loads an embedding model."""

from __future__ import annotations

import math
import os
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from norma.core import (
    VectorDimensionError,
    VectorValidationError,
    normalize_unit_vector,
)
from norma.retrieval import pack_f32, unpack_f32

from lake import chunk_index

FORMAT = "chunk-cosine-f32-v1"
MAX_VECTORS = 20000


@dataclass(frozen=True)
class VectorQuery:
    """Already encoded query and explicit local index identity."""

    index: Path
    model_identity: str
    values: tuple[float, ...]
    min_score: float = 0.65

    def __post_init__(self) -> None:
        normalize(self.values)
        if not -1 <= self.min_score <= 1 or not math.isfinite(self.min_score):
            raise ValueError("invalid vector score threshold")


def normalize(values: list[float] | tuple[float, ...]) -> tuple[float, ...]:
    """Validate finite dimensions and return a unit vector via ``norma``."""
    try:
        return normalize_unit_vector(values, max_dimension=1024)
    except VectorValidationError as exc:
        raise ValueError(str(exc)) from exc


def write_index(
    path: Path, chunks: list[dict], vectors: list[list[float]], *, model_identity: str
) -> dict:
    """Create a new independent index, failing closed on invalid/mixed batches."""
    if path.exists() or not 1 <= len(chunks) == len(vectors) <= MAX_VECTORS:
        raise ValueError("new index requires 1..20000 aligned chunks/vectors")
    normalized = [normalize(v) for v in vectors]
    dimensions = len(normalized[0])
    if any(len(v) != dimensions for v in normalized):
        raise ValueError("mixed vector dimensions")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix="vector-", suffix=".db", dir=path.parent)
    os.close(fd)
    staging = Path(temporary)
    conn = sqlite3.connect(staging)
    try:
        conn.execute(
            "CREATE TABLE metadata(format TEXT,model_identity TEXT,dimension INTEGER,count INTEGER)"
        )
        conn.execute(
            "CREATE TABLE vectors(chunk_id TEXT PRIMARY KEY,item_id TEXT,version TEXT,values_blob BLOB)"
        )
        with conn:
            conn.execute(
                "INSERT INTO metadata VALUES(?,?,?,?)",
                (FORMAT, model_identity, dimensions, len(chunks)),
            )
            conn.executemany(
                "INSERT INTO vectors VALUES(?,?,?,?)",
                [
                    (
                        c["chunk_id"],
                        c["item_id"],
                        c["version_sha256"],
                        pack_f32(v),
                    )
                    for c, v in zip(chunks, normalized)
                ],
            )
    finally:
        conn.close()
        # Failed writes leave only an unpublished private diagnostic file.
    try:
        os.link(staging, path)  # Atomic, and never overwrites another publisher.
    finally:
        staging.unlink(missing_ok=True)
    return {
        "format": FORMAT,
        "model_identity": model_identity,
        "dimension": dimensions,
        "count": len(chunks),
    }


def candidates(
    conn: sqlite3.Connection,
    query: VectorQuery,
    *,
    columns: str,
    join: str,
    where: list[str],
    params: list,
    pool_size: int,
    deadline: float,
) -> tuple[list[sqlite3.Row], dict]:
    """Apply source constraints before exact cosine ranking, on one read snapshot.

    The external index is attached read-only. Stale chunks cannot join current
    evidence. Missing vectors are reported; no write or re-encoding is attempted.
    """
    path = query.index.resolve()
    if not path.is_file() or path.stat().st_size > 160 * 1024**2:
        raise ValueError("vector index missing or exceeds size limit")
    if not chunk_index.index_available(conn):
        raise ValueError("current chunk index unavailable")
    conn.execute("ATTACH DATABASE ? AS semantic", (path.as_uri() + "?mode=ro",))
    meta = conn.execute("SELECT * FROM semantic.metadata").fetchall()
    if len(meta) != 1 or tuple(meta[0])[:2] != (FORMAT, query.model_identity):
        raise ValueError("vector model identity mismatch")
    dimensions, count = meta[0]["dimension"], meta[0]["count"]
    if dimensions != len(query.values) or not 1 <= count <= MAX_VECTORS:
        raise ValueError("invalid vector index dimensions/count")
    actual = conn.execute("SELECT count(*) FROM semantic.vectors").fetchone()[0]
    if actual != count:
        raise ValueError("vector index count mismatch")
    values = normalize(query.values)

    def cosine(blob: bytes) -> float:
        if time.monotonic() > deadline:
            raise ValueError("vector deadline or dimension violation")
        try:
            vector = unpack_f32(blob, dimensions)
        except VectorDimensionError as exc:
            raise ValueError("vector deadline or dimension violation") from exc
        if any(not math.isfinite(v) for v in vector):
            raise ValueError("nonfinite stored vector")
        if abs(sum(v * v for v in vector) - 1) > 0.001:
            raise ValueError("stored vector is not normalized")
        return sum(a * b for a, b in zip(vector, values))

    conn.create_function("vector_cosine", 1, cosine)
    missing = conn.execute(
        "SELECT count(*) FROM evidence_chunks_v1 c WHERE NOT EXISTS (SELECT 1 FROM semantic.vectors v WHERE v.chunk_id=c.chunk_id AND v.version=c.version_sha256 AND v.item_id=c.item_id)"
    ).fetchone()[0]
    rows = conn.execute(
        f"SELECT {columns}, vector_cosine(v.values_blob) AS channel_score, "
        "c.chunk_id AS matched_chunk_id,c.version_sha256 AS matched_chunk_version, "
        "c.start AS matched_chunk_start,c.end AS matched_chunk_end,c.text AS matched_chunk_text, "
        "max(0,c.start-180) AS chunk_preview_start,substr(i.body,max(0,c.start-180)+1,2360) AS chunk_preview "
        "FROM semantic.vectors v JOIN evidence_chunks_v1 c ON c.chunk_id=v.chunk_id "
        "AND c.version_sha256=v.version AND c.item_id=v.item_id "
        f"JOIN items i ON i.item_id=c.item_id {join} WHERE {' AND '.join(where)} "
        "AND channel_score >= ? ORDER BY channel_score DESC,c.chunk_id LIMIT ?",
        [*params, query.min_score, pool_size],
    ).fetchall()
    return rows, {
        "format": FORMAT,
        "model_identity": query.model_identity,
        "count": count,
        "missing_chunks": missing,
        "min_score": query.min_score,
        "candidate_unit": "chunks_before_parent_dedup",
    }
