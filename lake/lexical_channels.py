"""Construct bounded lexical candidate queries with shared source filters."""

from __future__ import annotations

import re
import sqlite3

from lake import chunk_index
from lake.chinese_index import index_available
from lake.query_analysis import QueryAnalysis


def candidate_channels(
    conn: sqlite3.Connection,
    *,
    columns: str,
    join: str,
    where: list[str],
    params: list,
    terms: list[str],
    analysis: QueryAnalysis,
    pool_size: int,
    use_chunks: bool = True,
) -> tuple[list[tuple[str, str, list]], dict]:
    """Return per-channel SQL and optional-index state; never writes schema.

    Explicit terms retain the previous substring semantics. Natural Chinese
    uses bigram overlap, from the optional index or an equivalent scan fallback.
    Identifier guards apply before each pool's LIMIT, so near names cannot
    crowd the exact identifier out of a bounded candidate window.
    """
    filters = [*where]
    values = [*params]
    if analysis.phrase:
        filters.append(
            "(instr(substr(i.body,1,200000),?)>0 OR instr(substr(coalesce(i.title,''),1,300),?)>0)"
        )
        values.extend([analysis.phrase, analysis.phrase])
    if analysis.identifiers:
        filters.append(
            "identifier_matches(substr(coalesce(i.title,''),1,300) || "
            "char(10) || substr(i.body,1,200000))"
        )
    scope = " AND ".join(filters)
    identifiers = {value.casefold() for value in analysis.identifiers}
    fts = " OR ".join(
        '"'
        + t.replace('"', '""')
        + '"'
        + ("" if t.rstrip(".").casefold() in identifiers else "*")
        for t in terms
    )
    channels = [
        (
            "fts_bm25",
            (
                f"SELECT {columns}, bm25(items_fts) AS channel_score FROM items_fts "
                f"JOIN items i ON i.rowid=items_fts.rowid {join} WHERE {scope} "
                "AND items_fts MATCH ? ORDER BY bm25(items_fts), i.item_id LIMIT ?"
            ),
            [*values, fts, pool_size],
        )
    ]
    chunk_state = {"mode": "disabled_or_unavailable"}
    if use_chunks and chunk_index.index_available(conn):
        chunk_terms = list(dict.fromkeys([*terms, *analysis.chinese]))
        chunk_match = " OR ".join('"' + t.replace('"', '""') + '"' for t in chunk_terms)
        channels.append(
            (
                "chunk_fts",
                (
                    f"SELECT {columns}, bm25(chunks_fts_v1) AS channel_score, "
                    "c.chunk_id AS matched_chunk_id,c.version_sha256 AS matched_chunk_version, "
                    "c.start AS matched_chunk_start,c.end AS matched_chunk_end, "
                    "c.text AS matched_chunk_text, "
                    "max(0,c.start-180) AS chunk_preview_start, "
                    "substr(i.body,max(0,c.start-180)+1,2360) AS chunk_preview "
                    "FROM chunks_fts_v1 JOIN evidence_chunks_v1 c ON c.rowid=chunks_fts_v1.rowid "
                    f"JOIN items i ON i.item_id=c.item_id {join} WHERE {scope} AND chunks_fts_v1 MATCH ? "
                    "ORDER BY bm25(chunks_fts_v1),c.chunk_id LIMIT ?"
                ),
                [*values, chunk_match, pool_size],
            )
        )
        missing = conn.execute(
            "SELECT count(*) FROM items i WHERE tombstone=0 AND NOT EXISTS "
            "(SELECT 1 FROM evidence_chunks_v1 c WHERE c.item_id=i.item_id)"
        ).fetchone()[0]
        chunk_state = {
            "mode": "versioned_chunk_fts",
            "missing_documents": missing,
            "candidate_unit": "chunks_before_parent_dedup",
            "configuration": dict(
                conn.execute(
                    "SELECT format,size,overlap FROM chunk_index_meta"
                ).fetchone()
            ),
        }
    chinese = list(analysis.chinese) or [
        t for t in terms if re.search(r"[\u3400-\u9fff]", t)
    ]
    state = {
        "mode": "explicit_substring",
        "missing_documents": None,
        "chunks": chunk_state,
    }
    indexed = bool(analysis.chinese) and index_available(conn)
    if indexed:
        match = " OR ".join('"' + pair + '"' for pair in chinese)
        channels.append(
            (
                "chinese_bigram_fts",
                (
                    f"SELECT {columns}, bm25(items_cjk_v1) AS channel_score FROM items_cjk_v1 "
                    f"JOIN items i ON i.rowid=items_cjk_v1.rowid {join} WHERE {scope} "
                    "AND items_cjk_v1 MATCH ? ORDER BY bm25(items_cjk_v1), i.item_id LIMIT ?"
                ),
                [*values, match, pool_size],
            )
        )
        missing = conn.execute(
            "SELECT count(*) FROM items i WHERE i.tombstone=0 AND NOT EXISTS "
            "(SELECT 1 FROM items_cjk_v1 c WHERE c.rowid=i.rowid)"
        ).fetchone()[0]
        state = {
            "mode": "bigram_index",
            "missing_documents": missing,
            "chunks": chunk_state,
        }
        if not missing:
            return channels, state
        filters.append(
            "NOT EXISTS (SELECT 1 FROM items_cjk_v1 c WHERE c.rowid=i.rowid)"
        )
        scope = " AND ".join(filters)
    elif analysis.chinese:
        state = {
            "mode": "bigram_scan",
            "missing_documents": None,
            "chunks": chunk_state,
        }
    if chinese:
        body = "substr(i.body,1,200000)" if analysis.chinese else "i.body"
        title = (
            "substr(coalesce(i.title,''),1,300)"
            if analysis.chinese
            else "coalesce(i.title,'')"
        )
        hits = " + ".join(
            f"(instr({body}, ?) > 0 OR instr({title}, ?) > 0)" for _ in chinese
        )
        name = "chinese_bigram_scan" if analysis.chinese else "chinese_substring"
        channels.append(
            (
                name,
                (
                    f"SELECT {columns}, ({hits}) AS channel_score FROM items i {join} "
                    f"WHERE {scope} AND channel_score > 0 "
                    "ORDER BY channel_score DESC, julianday(i.captured_at) DESC, i.item_id LIMIT ?"
                ),
                [*[v for term in chinese for v in (term, term)], *values, pool_size],
            )
        )
    return channels, state
