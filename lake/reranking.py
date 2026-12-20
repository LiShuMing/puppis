"""Optional fixed-pool numeric reranking and conservative evidence deduplication."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence

from norma.blobs import sha256_bytes
from norma.core import NormaError
from norma.retrieval import GuardedReranker, RerankCandidate


class _PrecomputedScoreReranker:
    """Thin Norma Reranker adapter backed by SQLite vector cosine scores."""

    def __init__(self, scores: dict[str, float]) -> None:
        self._scores = scores

    def score(
        self,
        query: str,
        candidates: Sequence[RerankCandidate],
    ) -> Sequence[tuple[str, float]]:
        del query
        return [
            (cand.doc_id, float(self._scores[cand.doc_id]))
            for cand in candidates
            if cand.doc_id in self._scores
        ]


def rerank(
    conn: sqlite3.Connection, ordered: list[str], *, limit: int, threshold: float
) -> tuple[list[str], dict]:
    """Rerank a fixed RRF prefix with the validated vector cosine UDF via ``GuardedReranker``.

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
    candidates = [
        RerankCandidate(doc_id=key, text="", base_score=-2.0) for key in pool
    ]
    try:
        outcome = GuardedReranker(
            _PrecomputedScoreReranker(scores),
            max_pool_size=len(pool),
            preserve_pool=True,
            fallback_on_error=False,
        ).rerank("", candidates, limit=len(pool))
    except NormaError as exc:
        raise ValueError(str(exc)) from exc

    positions = {key: n for n, key in enumerate(pool)}
    ranked = [item.doc_id for item in outcome.results]
    # A recall threshold is not a relevance classifier. In particular, code
    # identifiers can have low cosine scores despite exact literal evidence.
    # Keep the entire fixed pool, preserving RRF order for near-tied scores.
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
            sha256_bytes(row["body"].encode()),
        )
        if identity in seen:
            duplicates[key] = seen[identity]
        else:
            seen[identity] = key
            kept.append(key)
    return kept, duplicates
