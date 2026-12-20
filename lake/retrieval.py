"""Bounded, read-only retrieval shared by local and model-assisted consumers."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from norma.retrieval import fuse_channels

from lake import reranking, vector_index
from lake.db import default_db_path
from lake.evidence import version_digest
from lake.lexical_channels import candidate_channels
from lake.passages import select_excerpt
from lake.query_analysis import QueryAnalysis, analyze_query, identifier_pattern
from lake.query_constraints import QueryConstraints, literal_matches, parse_constraints
from lake.search_config import SearchConfig

_QUERY_META = {
    "提问",
    "问题",
    "用户",
    "助手",
    "用户提问",
    "助手建议",
    "用户问题",
    "历史资料",
    "主题",
    "相关主题",
    "区分",
    "总结",
    "讨论",
}


def _chunk_coverage(chunk: sqlite3.Row, terms: list[str]) -> int:
    """Score a bounded parent preview using distinct literal query terms."""
    return sum(
        bool(re.search(re.escape(term), chunk["matched_chunk_text"], re.IGNORECASE))
        for term in terms
    )


def query_terms(query: str, terms: list[str] | None = None) -> list[str]:
    if not isinstance(query, str) or not 1 <= len(query.strip()) <= 2000:
        raise ValueError("question must contain 1..2000 characters")
    values = (
        terms
        if terms is not None
        else re.findall(
            r"[A-Za-z0-9_][A-Za-z0-9_.+-]{1,63}|[\u3400-\u9fff]{2,32}", query
        )
    )
    if not isinstance(values, list) or len(values) > 32:
        raise ValueError("terms must be a short list")
    result = []
    expanded = []
    for value in values:
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= 64:
            raise ValueError("each term must contain 1..64 characters")
        value = value.strip()
        if value in _QUERY_META:
            continue
        if re.search(r"[A-Za-z]", value) and re.search(r"[\u3400-\u9fff]", value):
            expanded.extend(re.findall(r"[A-Za-z0-9_.+-]+|[\u3400-\u9fff]+", value))
        else:
            expanded.append(value)
    for value in expanded:
        if value.casefold() not in {t.casefold() for t in result}:
            result.append(value)
    return result[:8]


def retrieve(
    query: str,
    *,
    terms: list[str] | None = None,
    source: str | None = None,
    since_days: int | None = None,
    limit: int = 8,
    max_chars: int = 14000,
    db_path: str | Path | None = None,
    config: SearchConfig | None = None,
    vector_query: vector_index.VectorQuery | None = None,
) -> dict:
    """FTS relevance + optional Chinese bigram index, fused by reciprocal rank.

    Unlike legacy search, this never initializes or seeds a database. The JSON
    evidence array, including metadata, fits max_chars; it is not a token bound.
    config controls the independent candidate pool and optional diagnostic data,
    which is outside that evidence budget. Diagnostics contain no extra body text.
    """
    started = time.monotonic()
    config = config or SearchConfig()
    pool_size = config.pool_size(limit)
    automatic_chinese = terms is None
    terms = query_terms(query, terms)
    analysis = (
        QueryAnalysis()
        if config.legacy
        else analyze_query(
            query, automatic_chinese=automatic_chinese, identifier_terms=terms
        )
    )
    constraints = (
        parse_constraints(
            query, reference_time=config.reference_time, timezone=config.timezone
        )
        if config.interpret_constraints and not config.legacy
        else QueryConstraints()
    )
    if automatic_chinese and not config.legacy:
        terms = (
            [t for t in terms if not re.search(r"[\u3400-\u9fff]", t)]
            + list(analysis.chinese)
        )[:8]
    if not 1 <= limit <= 20 or not 2000 <= max_chars <= 20000:
        raise ValueError("limit must be 1..20 and max_chars 2000..20000")
    if since_days is not None and not 0 <= since_days <= 36500:
        raise ValueError("since_days must be 0..36500")
    path = Path(db_path or default_db_path()).resolve()
    if not path.is_file():
        raise ValueError("evidence database does not exist; import a source first")
    result = {
        "query": query,
        "terms": terms,
        "items": [],
        "count": 0,
        "retrieval": "lexical_rrf_legacy" if config.legacy else "lexical_rrf_cjk_v1",
        "max_evidence_chars": max_chars,
        "warnings": list(analysis.warnings),
    }
    if not config.legacy:
        result["query_analysis"] = {
            "version": "cjk-bigram-v1",
            "chinese_bigrams": list(analysis.chinese),
            "exact_identifiers": list(analysis.identifiers),
            "automatic_chinese": automatic_chinese,
            "literal_chinese_phrase": analysis.phrase,
        }
        result["query_constraints"] = {
            "version": "literal-date-v1",
            **asdict(constraints),
            "timezone": config.timezone,
        }
        if constraints.required_literals:
            result["warnings"] = [
                w
                for w in result["warnings"]
                if w != "lexical_only_negation_not_interpreted"
            ]
        if constraints.captured_from:
            result["warnings"] = [
                w
                for w in result["warnings"]
                if not w.startswith("relative_time_not_inferred")
            ]
        result["warnings"].extend(constraints.warnings)
    trace = None
    if config.diagnostics:
        trace = {
            "pipeline": "lexical-rrf-v2" if config.legacy else "lexical-rrf-cjk-v1",
            "candidate_limit_per_channel": pool_size,
            "rank_constant": config.rank_constant,
            "legacy": config.legacy,
            "channels": {},
            "candidates": [],
            "context_ids": [],
            "selected_ids": [],
            "budget_rejected_ids": [],
            "truncated_ids": [],
            "timings_ms": {},
            "complete": True,
        }
        result["diagnostics"] = trace
    if not terms:
        if trace is not None:
            trace["timings_ms"]["total"] = (time.monotonic() - started) * 1000
        result["warnings"].append("no_search_terms")
        return result
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
    try:
        conn.row_factory = sqlite3.Row
        conn.create_function(
            "current_evidence_version",
            6,
            lambda body, title, url, at, connector, meta: version_digest(
                body, title, url, at, connector, json.loads(meta)
            ),
        )
        patterns = identifier_pattern(analysis.identifiers)
        conn.create_function(
            "identifier_matches", 1, lambda text: int(all(p.search(text) for p in patterns))
        )
        conn.create_function(
            "literal_predicates_match",
            1,
            lambda text: int(literal_matches(text, constraints.required_literals)),
        )
        deadline = time.monotonic() + 3
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        where, params = ["i.tombstone = 0"], []
        if source:
            where.append("i.connector_id = ?")
            params.append(source)
        if since_days is not None:
            now = (
                datetime.fromisoformat(config.reference_time)
                if config.reference_time
                else datetime.now(UTC)
            )
            cutoff = (now - timedelta(days=since_days)).isoformat()
            where.append("julianday(i.captured_at) >= julianday(?)")
            params.append(cutoff)
        if constraints.captured_from:
            where.extend(
                [
                    "julianday(i.captured_at) >= julianday(?)",
                    "julianday(i.captured_at) < julianday(?)",
                ]
            )
            params.extend([constraints.captured_from, constraints.captured_before])
        if constraints.required_literals:
            where.append(
                "literal_predicates_match(substr(coalesce(i.title,''),1,300) || char(10) || substr(i.body,1,200000))"
            )
        columns = """i.item_id, i.connector_id, i.kind, substr(i.title,1,300) AS title,
            substr(i.body,1,200000) AS body, length(i.body) AS source_body_length, coalesce(length(i.title),0) AS source_title_length, i.source_url, i.captured_at,
            current_evidence_version(i.body,i.title,i.source_url,i.captured_at,i.connector_id,
                coalesce(d.provenance_json,json_object('source',i.provenance))) AS version_sha256,
            i.trust_level, i.provenance, d.provenance_json"""
        join = "LEFT JOIN item_details d ON d.item_id = i.item_id"
        ranked, channel_rankings, raw_scores, matched_chunks = {}, {}, {}, {}
        conn.execute("BEGIN")  # One read snapshot across index, source and context.
        try:
            channels, index_state = candidate_channels(
                conn,
                columns=columns,
                join=join,
                where=where,
                params=params,
                terms=terms,
                analysis=analysis,
                pool_size=pool_size,
                use_chunks=config.use_chunks and not config.legacy,
            )
        except sqlite3.OperationalError as exc:
            if "interrupted" not in str(exc):
                raise
            channels, index_state = [], {"mode": "inspection_timeout"}
            result["warnings"].append("retrieval_deadline_reached; partial_candidates")
            if trace is not None:
                trace["complete"] = False
        if analysis.chinese:
            if index_state["mode"] == "bigram_scan":
                result["warnings"].append(
                    "chinese_index_unavailable; bounded_scan_fallback"
                )
            elif index_state.get("missing_documents"):
                result["warnings"].append(
                    "chinese_index_incomplete; missing_rows_scan_fallback"
                )
        if index_state.get("chunks", {}).get("missing_documents"):
            result["warnings"].append(
                "chunk_index_incomplete; whole_message_lexical_fallback"
            )
        result["index_versions"] = {
            "chinese": index_state["mode"],
            "chunks": index_state.get("chunks"),
        }
        if trace is not None:
            trace["chinese_index"] = index_state
            trace["channels"] = {
                name: {"status": "not_run", "count": 0} for name, _, _ in channels
            }
        if vector_query is not None and not config.legacy and not analysis.identifiers:
            channels.append(("vector_cosine", None, []))
        for name, sql, values in channels:
            channel_started = time.monotonic()
            try:
                if name == "vector_cosine":
                    filters, vector_params = [*where], [*params]
                    if analysis.identifiers:
                        filters.append(
                            "identifier_matches(substr(coalesce(i.title,''),1,300) || char(10) || substr(i.body,1,200000))"
                        )
                    if analysis.phrase:
                        filters.append(
                            "(instr(substr(i.body,1,200000),?)>0 OR instr(substr(coalesce(i.title,''),1,300),?)>0)"
                        )
                        vector_params.extend([analysis.phrase, analysis.phrase])
                    rows, vector_state = vector_index.candidates(
                        conn,
                        vector_query,
                        columns=columns,
                        join=join,
                        where=filters,
                        params=vector_params,
                        pool_size=pool_size,
                        deadline=deadline,
                    )
                    result["vector_index"] = vector_state
                    if config.semantic_mode == "fallback" and ranked:
                        rows = []
                        vector_state["routing"] = "lexical_candidates_preserved"
                    else:
                        result["retrieval"] = (
                            "hybrid_rrf_local_vector_v1"
                            if config.semantic_mode == "fuse"
                            else "lexical_with_local_vector_fallback_v1"
                        )
                        vector_state["routing"] = config.semantic_mode
                    if vector_state["missing_chunks"]:
                        result["warnings"].append(
                            "vector_index_incomplete; lexical_fallback_for_missing_chunks"
                        )
                else:
                    rows = conn.execute(sql, values).fetchall()
            except (ValueError, sqlite3.DatabaseError) as exc:
                if name == "vector_cosine":
                    result["warnings"].append(
                        "vector_channel_unavailable; lexical_fallback"
                    )
                    if trace is not None:
                        trace["channels"][name] = {
                            "status": "fallback",
                            "count": 0,
                            "error_type": type(exc).__name__,
                        }
                    continue
                if not isinstance(
                    exc, sqlite3.OperationalError
                ) or "interrupted" not in str(exc):
                    raise
                result["warnings"].append(
                    "retrieval_deadline_reached; partial_candidates"
                )
                if trace is not None:
                    trace["complete"] = False
                    trace["channels"][name] = {
                        "status": "timeout",
                        "count": 0,
                        "elapsed_ms": (time.monotonic() - channel_started) * 1000,
                    }
                break
            if trace is not None:
                trace["channels"][name] = {
                    "status": "ok",
                    "count": len(rows),
                    "elapsed_ms": (time.monotonic() - channel_started) * 1000,
                }
            channel_rankings[name] = [row["item_id"] for row in rows]
            for row in rows:
                key = row["item_id"]
                ranked[key] = row
                raw_scores.setdefault(key, {}).setdefault(name, row["channel_score"])
                if name in {"chunk_fts", "vector_cosine"}:
                    current_chunk = matched_chunks.get(key)

                    # BM25 picks parent candidates; preview coverage picks a
                    # representative chunk without changing those parent ranks.
                    if current_chunk is None or _chunk_coverage(
                        row, terms
                    ) > _chunk_coverage(current_chunk, terms):
                        matched_chunks[key] = row
        fusion_started = time.monotonic()
        fused = {
            hit.doc_id: hit
            for hit in fuse_channels(channel_rankings, rrf_k=config.rank_constant)
        }
        scores = {key: hit.score for key, hit in fused.items()}
        ordered = sorted(scores, key=lambda k: (-scores[k], k))
        if config.rerank and not config.legacy:
            if analysis.identifiers:
                result["reranking"] = {
                    "method": "exact_identifier_lexical_order",
                    "pool_size": len(ordered),
                }
            elif "vector_index" in result and time.monotonic() < deadline:
                try:
                    ordered, rerank_trace = reranking.rerank(
                        conn, ordered, limit=pool_size, threshold=vector_query.min_score
                    )
                    result["reranking"] = {
                        "method": rerank_trace["method"],
                        "pool_size": len(rerank_trace["pool"]),
                    }
                    if trace is not None:
                        trace["reranking"] = rerank_trace
                    if rerank_trace["missing_vectors"]:
                        result["warnings"].append(
                            "reranking_incomplete; lexical_order_for_unencoded_candidates"
                        )
                except (sqlite3.DatabaseError, ValueError):
                    result["warnings"].append("reranking_unavailable; rrf_fallback")
            else:
                result["warnings"].append("reranking_unavailable; rrf_fallback")
        if trace is not None:
            trace["candidates"] = [
                {
                    "item_id": key,
                    "score": scores[key],
                    "channels": {
                        name: {
                            "rank": rank,
                            "rrf": fused[key].channel_contributions[name],
                            "raw_score": raw_scores[key][name],
                        }
                        for name, rank in fused[key].channel_ranks.items()
                    },
                }
                for key in ordered
            ]
            trace["timings_ms"]["fusion"] = (time.monotonic() - fusion_started) * 1000
        context_started = time.monotonic()
        # Include the question immediately preceding a matched assistant reply.
        # This is context, never proof that a user accepted the assistant's advice.
        targets, conversations = [], set()
        for key in ordered:
            details = ranked[key]["provenance_json"]
            meta = json.loads(details) if details else {}
            cid, seq = meta.get("conversation_id"), meta.get("sequence")
            if (
                meta.get("author_role") == "assistant"
                and cid
                and isinstance(seq, int)
                and cid not in conversations
            ):
                targets.append((key, cid, seq))
                conversations.add(cid)
            if len(targets) == 4:
                break
        context_for = {}
        if targets and time.monotonic() < deadline:
            placeholders = ",".join("(?,?,?)" for _ in targets)
            sql = f"""WITH targets(target_id,cid,seq) AS (VALUES {placeholders}),
                context AS (
                  SELECT {columns}, t.target_id,
                    row_number() OVER (PARTITION BY t.target_id ORDER BY
                      CAST(json_extract(d.provenance_json,'$.sequence') AS INTEGER) DESC, i.item_id) AS rn
                  FROM targets t JOIN item_details d
                    ON json_extract(d.provenance_json,'$.conversation_id')=t.cid
                  JOIN items i ON i.item_id=d.item_id
                  WHERE {" AND ".join(where)}
                    AND json_extract(d.provenance_json,'$.author_role')='user'
                    AND CAST(json_extract(d.provenance_json,'$.sequence') AS INTEGER)<=t.seq)
                SELECT * FROM context WHERE rn=1"""
            try:
                for row in conn.execute(
                    sql, [*[v for target in targets for v in target], *params]
                ):
                    key = row["item_id"]
                    if key not in ranked:
                        ranked[key], scores[key] = row, scores[row["target_id"]]
                        context_for[key] = row["target_id"]
                    if key not in ordered:
                        ordered.insert(ordered.index(row["target_id"]), key)
            except sqlite3.OperationalError as exc:
                if "interrupted" not in str(exc):
                    raise
                result["warnings"].append("context_deadline_reached")
                if trace is not None:
                    trace["complete"] = False
        elif targets:
            result["warnings"].append("context_deadline_reached")
            if trace is not None:
                trace["complete"] = False
        if trace is not None:
            trace["context_ids"] = list(context_for)
            trace["timings_ms"]["context"] = (time.monotonic() - context_started) * 1000
        selection_started = time.monotonic()
        if config.deduplicate and not config.legacy:
            ordered, duplicates = reranking.deduplicate(ordered, ranked)
            if trace is not None:
                trace["duplicates"] = duplicates
        # First pass spreads the evidence over conversations; a second pass may
        # fill unused capacity. Context and its assistant reply share a two-item slot.
        counts, diverse, overflow = {}, [], []
        for key in ordered:
            details = ranked[key]["provenance_json"]
            meta = json.loads(details) if details else {}
            group = meta.get("conversation_id") or key
            if counts.get(group, 0) < 2:
                diverse.append(key)
                counts[group] = counts.get(group, 0) + 1
            else:
                overflow.append(key)
        for key in [*diverse, *overflow]:
            row = ranked[key]
            body = row["body"] or ""
            if key in matched_chunks:
                chunk = matched_chunks[key]
                chunk_terms = list(
                    dict.fromkeys(
                        [*constraints.required_literals, *terms, *analysis.chinese]
                    )
                )[:8]
                relative, excerpt = select_excerpt(chunk["chunk_preview"], chunk_terms)
                start = chunk["chunk_preview_start"] + relative
            elif config.legacy:
                positions = [body.casefold().find(t.casefold()) for t in terms]
                start = max(0, min((p for p in positions if p >= 0), default=0) - 180)
                excerpt = body[start : start + 1600]
            else:
                passage_terms = list(
                    dict.fromkeys(
                        list(constraints.required_literals)
                        + [t for t in terms if t.casefold() in body.casefold()]
                        + [t for t in analysis.chinese if t in body]
                    )
                )[:8]
                start, excerpt = select_excerpt(body, passage_terms or terms)
            provenance = (
                json.loads(row["provenance_json"])
                if row["provenance_json"]
                else {
                    "source": row["provenance"],
                    "human_reviewed": False,
                }
            )
            item = {
                "item_id": key,
                "version_sha256": row["version_sha256"],
                "title": row["title"],
                "text": excerpt,
                "source_url": row["source_url"],
                "captured_at": row["captured_at"],
                "connector_id": row["connector_id"],
                "trust_level": row["trust_level"],
                "role": provenance.get("author_role", "unknown"),
                "provenance": provenance,
                "excerpt_start": start,
                "score": round(scores[key], 6),
                "selection_reason": "preceding_user_context"
                if key in context_for
                else "keyword_match",
            }
            if key in matched_chunks:
                chunk = matched_chunks[key]
                item["matched_chunk"] = {
                    "chunk_id": chunk["matched_chunk_id"],
                    "version_sha256": chunk["matched_chunk_version"],
                    "start": chunk["matched_chunk_start"],
                    "end": chunk["matched_chunk_end"],
                }
            if key in context_for:
                item["context_for"] = context_for[key]
            if (
                len(json.dumps([*result["items"], item], ensure_ascii=False))
                > max_chars
            ):
                # Fit an actual excerpt instead of discarding an entire candidate
                # and emitting the same warning for every remaining result.
                overhead = len(
                    json.dumps(
                        [*result["items"], {**item, "text": ""}], ensure_ascii=False
                    )
                )
                available = max_chars - overhead
                if "evidence_character_budget_reached" not in result["warnings"]:
                    result["warnings"].append("evidence_character_budget_reached")
                if available < min(160, len(item["text"])):
                    if trace is not None:
                        trace["budget_rejected_ids"].append(key)
                    continue
                if trace is not None:
                    trace["truncated_ids"].append(key)
                item["text"] = item["text"][:available]
                while (
                    item["text"]
                    and len(json.dumps([*result["items"], item], ensure_ascii=False))
                    > max_chars
                ):
                    item["text"] = item["text"][:-16]
                if not item["text"]:
                    continue
            result["items"].append(item)
            if len(result["items"]) == limit:
                break
        if trace is not None:
            trace["selected_ids"] = [item["item_id"] for item in result["items"]]
            trace["timings_ms"]["selection"] = (
                time.monotonic() - selection_started
            ) * 1000
    finally:
        conn.close()
    if trace is not None:
        trace["timings_ms"]["total"] = (time.monotonic() - started) * 1000
    result["count"] = len(result["items"])
    result["evidence_chars"] = len(json.dumps(result["items"], ensure_ascii=False))
    return result


def read_entry(
    item_id: str,
    *,
    offset: int = 0,
    max_chars: int = 6000,
    db_path: str | Path | None = None,
) -> dict:
    """Read a bounded page without initializing, writing, or seeding the lake."""
    if not 0 <= offset <= 10000000 or not 1 <= max_chars <= 20000:
        raise ValueError("invalid text page bounds")
    path = Path(db_path or default_db_path()).resolve()
    if not path.is_file():
        raise ValueError("evidence database does not exist")
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
    try:
        conn.row_factory = sqlite3.Row
        conn.create_function(
            "evidence_version",
            6,
            lambda body, title, url, at, connector, meta: version_digest(
                body, title, url, at, connector, json.loads(meta)
            ),
        )
        row = conn.execute(
            """SELECT i.item_id, i.connector_id, i.kind, i.title,
            substr(i.body,?,?) AS text, length(i.body) AS text_chars,
            i.source_url, i.captured_at, i.trust_level, i.provenance,
            i.tombstone, d.provenance_json,
            evidence_version(i.body,i.title,i.source_url,i.captured_at,i.connector_id,
                coalesce(d.provenance_json,json_object('source',i.provenance))) AS version_sha256
            FROM items i
            LEFT JOIN item_details d USING(item_id) WHERE i.item_id=?""",
            (offset + 1, max_chars, item_id),
        ).fetchone()
        if row is None or row["tombstone"]:
            return {"error": "not_found", "item_id": item_id}
        result = dict(row)
        result["provenance"] = (
            json.loads(result.pop("provenance_json"))
            if row["provenance_json"]
            else {"source": row["provenance"], "human_reviewed": False}
        )
        result.pop("tombstone")
        result.update(
            offset=offset,
            next_offset=offset + len(result["text"])
            if offset + len(result["text"]) < result["text_chars"]
            else None,
        )
        return result
    finally:
        conn.close()
