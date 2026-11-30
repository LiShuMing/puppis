"""Optional fixed-pool numeric reranking and conservative evidence deduplication."""

from __future__ import annotations

import hashlib
import json
import sqlite3


def rerank(
    conn: sqlite3.Connection, ordered: list[str], *, limit: int, threshold: float
) -> tuple[list[str], dict]:
    """Rerank a fixed RRF prefix with the already validated vector cosine UDF.

    Missing encodings keep their relative lexical order after scored candidates.
    The SQL only touches current chunks; no new evidence ID can enter the pool.
    """
    pool = ordered[:limit]
    if not pool:
        return ordered, {
            "pool": [],
            "scores": {},
            "rejected": [],
            "missing_vectors": [],
            "method": "local_biencoder_max_chunk_cosine_v1",
        }
    placeholders = ",".join("?" for _ in pool)
    scores = dict(
        conn.execute(
            "SELECT c.item_id,max(vector_cosine(v.values_blob)) FROM semantic.vectors v "
            "JOIN evidence_chunks_v1 c ON c.chunk_id=v.chunk_id AND c.version_sha256=v.version AND c.item_id=v.item_id "
            f"WHERE c.item_id IN ({placeholders}) GROUP BY c.item_id",
            pool,
        ).fetchall()
    )
    positions = {key: n for n, key in enumerate(pool)}
    # A recall threshold is not a relevance classifier. In particular, code
    # identifiers can have low cosine scores despite exact literal evidence.
    # Keep the entire fixed pool, preserving RRF order for near-tied scores.
    ranked = sorted(pool, key=lambda k: (-scores.get(k, -2), positions[k]))
    selected, group = [], []
    anchor = None
    for key in ranked:
        score = scores.get(key, -2)
        if anchor is not None and anchor - score > 0.03:
            selected.extend(sorted(group, key=positions.get))
            group = []
            anchor = None
        if anchor is None:
            anchor = score
        group.append(key)
    selected.extend(sorted(group, key=positions.get))
    return selected, {
        "pool": pool,
        "scores": scores,
        "rejected": [],
        "below_recall_threshold": [
            key for key in pool if key in scores and scores[key] < threshold
        ],
        "tie_margin": 0.03,
        "missing_vectors": [key for key in pool if key not in scores],
        "method": "local_biencoder_max_chunk_cosine_v1",
    }


def deduplicate(ordered: list[str], ranked: dict) -> tuple[list[str], dict[str, str]]:
    """Collapse exact repeated messages within the same role/time/conversation."""
    kept, seen, duplicates = [], {}, {}
    for key in ordered:
        row = ranked[key]
        provenance = (
            json.loads(row["provenance_json"]) if row["provenance_json"] else {}
        )
        conversation = provenance.get("conversation_id")
        role = provenance.get("author_role")
        if (
            not conversation
            or not role
            or row["source_body_length"] > len(row["body"])
            or row["source_title_length"] > len(row["title"] or "")
        ):
            kept.append(key)
            continue
        identity = (
            conversation,
            role,
            row["connector_id"],
            row["captured_at"],
            row["title"],
            hashlib.sha256(row["body"].encode()).hexdigest(),
        )
        if identity in seen:
            duplicates[key] = seen[identity]
        else:
            seen[identity] = key
            kept.append(key)
    return kept, duplicates
