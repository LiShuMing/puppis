"""Lake read APIs: search / get / pack_work (metadata-first, BM25 FTS5 + sections)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from norma.context import ContextItem, ContextPacker
from norma.context import estimate_tokens as _norma_estimate_tokens

from lake.read_db import open_snapshot
from lake.retrieval import read_entry, retrieve  # noqa: F401
from lake.search_index import (
    build_search_predicates,
    extract_query_terms,
    make_snippet,
    score_section,
    split_markdown_sections,
    strip_frontmatter,
)

_CHARS_PER_TOKEN = 4
_DEFAULT_PACK_DAYS = 7
_DEFAULT_PACK_BUDGET = 3000
_DEFAULT_SEARCH_LIMIT = 20
_SH_TZ = timezone(timedelta(hours=8))


def _parse_ts(value: str) -> datetime:
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_SH_TZ)
    return dt


def _now() -> datetime:
    return datetime.now(_SH_TZ)


def _since_cutoff(since_days: int | None) -> datetime | None:
    if since_days is None:
        return None
    days = int(since_days)
    if not 0 <= days <= 36500:
        raise ValueError("since_days must be 0..36500")
    return _now() - timedelta(days=days)


def _estimate_tokens(text: str) -> int:
    """Delegate CJK+ASCII token estimation to ``norma.context.estimate_tokens``."""
    return _norma_estimate_tokens(text)


def _provenance(row: sqlite3.Row) -> dict[str, Any]:
    cols = set(row.keys())
    if "provenance_json" in cols and row["provenance_json"]:
        return json.loads(row["provenance_json"])
    return {"source": row["provenance"], "human_reviewed": False}


def _row_collection(row: sqlite3.Row, prov: dict[str, Any] | None = None) -> str | None:
    cols = set(row.keys())
    if "collection" in cols and row["collection"]:
        return str(row["collection"])
    p = prov if prov is not None else _provenance(row)
    col = p.get("collection")
    return str(col) if isinstance(col, str) and col else None


def _row_to_meta(row: sqlite3.Row, *, query: str | None = None) -> dict[str, Any]:
    prov = _provenance(row)
    return {
        "item_id": row["item_id"],
        "connector_id": row["connector_id"],
        "kind": row["kind"],
        "title": row["title"],
        "url": row["source_url"],
        "captured_at": row["captured_at"],
        "trust_level": row["trust_level"],
        "provenance": row["provenance"],
        "demo": bool(prov.get("demo", False)),
        "collection": _row_collection(row, prov),
        "rel_path": prov.get("rel_path"),
        "doc_status": prov.get("doc_status"),
        "snippet": make_snippet(row["body"], query=query),
    }


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _build_filter_clause(
    conn: sqlite3.Connection,
    *,
    q: str | None = None,
    source: str | None = None,
    since_days: int | None = None,
    collection: str | None = None,
) -> tuple[str, list[str], list[Any], str | None]:
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(items)")}
    collection_column = "i.collection" if "collection" in columns else "NULL"
    where = ["i.tombstone = 0"]
    params: list[Any] = []
    if source:
        where.append("i.connector_id = ?")
        params.append(source)
    if collection:
        clean_col = collection.strip().strip("/")
        if clean_col:
            where.append(
                f"({collection_column} = ? OR {collection_column} LIKE ? ESCAPE '\\')"
            )
            params.extend([clean_col, f"{_escape_like(clean_col)}/%"])
    cutoff = _since_cutoff(since_days)
    if cutoff is not None:
        where.append("julianday(i.captured_at) >= julianday(?)")
        params.append(cutoff.isoformat())

    table = "items i"
    rank = None
    if q and q.strip():
        fts_query, like_terms = build_search_predicates(q)
        if fts_query:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='items_search_fts'"
            ).fetchone():
                table = "items_search_fts sf JOIN items i ON i.item_id = sf.item_id"
                where.append("items_search_fts MATCH ?")
                params.append(fts_query)
                rank = "bm25(items_search_fts, 6.0, 2.0, 1.0)"
            else:
                # The previous two-column index is still present on legacy databases.
                table = "items_fts JOIN items i ON i.rowid = items_fts.rowid"
                where.append("items_fts MATCH ?")
                params.append(fts_query)
                rank = "bm25(items_fts, 6.0, 1.0)"
        for term in like_terms:
            esc = _escape_like(term)
            where.append(
                f"(i.title LIKE ? ESCAPE '\\' OR i.body LIKE ? ESCAPE '\\' OR COALESCE({collection_column}, '') LIKE ? ESCAPE '\\')"
            )
            params.extend([f"%{esc}%", f"%{esc}%", f"%{esc}%"])
    return table, where, params, rank


def search(
    q: str | None = None,
    source: str | None = None,
    since_days: int | None = None,
    limit: int | None = None,
    *,
    db_path: str | None = None,
    offset: int = 0,
    collection: str | None = None,
    sort: str | None = None,
) -> dict[str, Any]:
    """Metadata-first search (CJK-bigram + ASCII FTS5 BM25 when q set)."""
    conn = open_snapshot(db_path)
    try:
        lim = max(
            1, min(int(limit) if limit is not None else _DEFAULT_SEARCH_LIMIT, 100)
        )
        off = max(0, int(offset))
        table, where, params, rank = _build_filter_clause(
            conn, q=q, source=source, since_days=since_days, collection=collection
        )
        effective_sort = sort
        if effective_sort is None:
            effective_sort = (
                "relevance" if (q and q.strip() and since_days is None) else "recent"
            )
        if effective_sort not in {"relevance", "recent"}:
            raise ValueError("sort must be 'relevance' or 'recent'")

        if effective_sort == "relevance" and rank:
            order_by = f"{rank} ASC, julianday(i.captured_at) DESC, i.item_id ASC"
        else:
            order_by = "julianday(i.captured_at) DESC, i.item_id ASC"

        condition = " AND ".join(where)
        total = conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE {condition}", params
        ).fetchone()[0]
        rows = conn.execute(
            f"SELECT i.* FROM {table} WHERE {condition} ORDER BY {order_by} LIMIT ? OFFSET ?",
            [*params, lim, off],
        ).fetchall()
        items = [_row_to_meta(row, query=q) for row in rows]
        return {
            "items": items,
            "count": len(items),
            "total": total,
            "has_more": off + len(items) < total,
        }
    finally:
        conn.close()


def get(item_id: str, *, db_path: str | None = None) -> dict[str, Any]:
    """Fetch one Evidence item with body + source_url + provenance."""
    conn = open_snapshot(db_path)
    try:
        row = conn.execute(
            """
            SELECT *
            FROM items WHERE item_id = ?
            """,
            (item_id,),
        ).fetchone()
        if row is None:
            return {"error": "not_found", "item_id": item_id}
        if row["tombstone"]:
            return {"error": "tombstoned", "item_id": item_id}
        prov = _provenance(row)
        optional = dict(row)
        if (
            not optional.get("provenance_json")
            and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='item_details'"
            ).fetchone()
        ):
            details = conn.execute(
                "SELECT provenance_json, valid_from, valid_to FROM item_details WHERE item_id=?",
                (item_id,),
            ).fetchone()
            if details and details["provenance_json"]:
                optional.update(dict(details))
                prov = _provenance(details)
        return {
            "item_id": row["item_id"],
            "connector_id": row["connector_id"],
            "kind": row["kind"],
            "title": row["title"],
            "text": row["body"],
            "url": row["source_url"],
            "source_url": row["source_url"],
            "captured_at": row["captured_at"],
            "ingested_at": row["ingested_at"],
            "trust_level": row["trust_level"],
            "provenance": prov,
            "collection": _row_collection(row, prov),
            "valid_from": optional.get("valid_from"),
            "valid_to": optional.get("valid_to"),
            "content_sha256": optional.get("content_sha256"),
            "raw_uri": optional.get("raw_uri"),
        }
    finally:
        conn.close()


def _trim_to_budget(text: str, budget: int) -> str:
    """Hard-trim text via binary search so _estimate_tokens(text) <= budget."""
    if budget <= 0 or not text:
        return ""
    if _estimate_tokens(text) <= budget:
        return text
    lo, hi = 0, min(len(text), budget * _CHARS_PER_TOKEN)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = text[:mid]
        if _estimate_tokens(candidate) <= budget:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _select_pack_excerpt(
    body: str,
    *,
    query: str | None,
    max_chars: int,
) -> tuple[str, str | None]:
    """Pick the most relevant Markdown section (or clean lead body) within max_chars."""
    clean = strip_frontmatter(body or "").strip()
    if not clean:
        return "", None
    sections = split_markdown_sections(clean)
    terms = extract_query_terms(query)
    if terms and sections:
        ranked = sorted(
            enumerate(sections),
            key=lambda pair: (-score_section(pair[1], terms), pair[0]),
        )
        best_score = score_section(ranked[0][1], terms)
        if best_score > 0:
            picked_parts: list[str] = []
            primary_section = (
                ranked[0][1].get("heading_path") or ranked[0][1].get("heading") or None
            )
            used_chars = 0
            for _idx, sec in ranked[:2]:
                if score_section(sec, terms) <= 0:
                    break
                heading = sec.get("heading_path") or sec.get("heading") or ""
                sec_body = (sec.get("body") or "").strip()
                piece = f"### {heading}\n{sec_body}" if heading else sec_body
                if not piece:
                    continue
                if used_chars > 0 and used_chars + len(piece) > max_chars:
                    break
                if len(piece) > max_chars - used_chars:
                    allow = max(0, max_chars - used_chars)
                    if allow < 40 and picked_parts:
                        break
                    piece = piece[: max(0, allow - 3)].rstrip() + "..."
                picked_parts.append(piece)
                used_chars += len(piece) + 2
                if used_chars >= max_chars:
                    break
            if picked_parts:
                return "\n\n".join(picked_parts), primary_section

    # No query (or query matched only title/collection): pick first meaningful section/body.
    if sections:
        first_section = None
        for sec in sections:
            if (sec.get("body") or "").strip():
                first_section = sec
                break
        if first_section is not None:
            heading = (
                first_section.get("heading_path")
                or first_section.get("heading")
                or None
            )
            text = (first_section.get("body") or "").strip()
            if heading:
                text = f"### {heading}\n{text}"
            if len(text) > max_chars:
                text = text[: max_chars - 3].rstrip() + "..."
            return text, heading

    if len(clean) > max_chars:
        clean = clean[: max_chars - 3].rstrip() + "..."
    return clean, None


def pack_work(
    budget_tokens: int = 3000,
    since_days: int | None = 7,
    *,
    db_path: str | None = None,
    q: str | None = None,
    source: str | None = None,
    collection: str | None = None,
    all_time: bool = False,
) -> dict[str, Any]:
    """Assemble relevant or recent high-signal items into a work Pack with cites.

    Hard contract: token_estimate <= budget_tokens.
    """
    budget = int(budget_tokens)
    if budget < 0:
        raise ValueError("budget_tokens must be nonnegative")
    effective_days: int | None = (
        None if all_time else (int(since_days) if since_days is not None else None)
    )
    conn = open_snapshot(db_path)
    try:
        table, where, params, rank = _build_filter_clause(
            conn, q=q, source=source, since_days=effective_days, collection=collection
        )
        condition = " AND ".join(where)
        if q and q.strip() and rank:
            order_by = f"{rank} ASC, julianday(i.captured_at) DESC, i.item_id ASC"
            limit = 30
        else:
            order_by = "julianday(i.captured_at) DESC, i.item_id ASC"
            limit = 50
        rows = conn.execute(
            f"SELECT i.* FROM {table} WHERE {condition} ORDER BY {order_by} LIMIT ?",
            [*params, limit],
        ).fetchall()

        cutoff = _since_cutoff(effective_days)
        selected: list[dict[str, Any]] = []
        cites: list[dict[str, Any]] = []
        window_desc = (
            "all time" if effective_days is None else f"last {effective_days} day(s)"
        )
        topic_line = f"Topic: {q.strip()}\n" if q and q.strip() else ""
        scope_parts: list[str] = []
        if source:
            scope_parts.append(f"source={source}")
        if collection:
            scope_parts.append(f"collection={collection}")
        scope_line = f"Scope: {' · '.join(scope_parts)}\n" if scope_parts else ""
        header = (
            f"# Evidplane pack(work)\n"
            f"Window: {window_desc} · budget ≤ {budget} tokens\n"
            f"{topic_line}{scope_line}"
            f"Generated: {_now().isoformat()}\n\n"
        )
        header = _trim_to_budget(header, budget)
        used = _estimate_tokens(header)
        body_parts = [header]

        per_item_char_cap = 1600 if (q and q.strip()) else 600
        remain_budget = max(0, budget - used)
        if remain_budget > 0:
            pack_candidates: list[ContextItem] = []
            meta_by_id: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
            for row in rows:
                if cutoff is not None and _parse_ts(row["captured_at"]) < cutoff:
                    continue
                prov = _provenance(row)
                col = _row_collection(row, prov)
                title = row["title"] or row["item_id"]
                excerpt, matched_section = _select_pack_excerpt(
                    row["body"] or "",
                    query=q,
                    max_chars=per_item_char_cap,
                )
                meta_bits = [f"source: `{row['connector_id']}`", f"kind: `{row['kind']}`"]
                if col:
                    meta_bits.append(f"collection: `{col}`")
                meta_bits.append(f"at: {row['captured_at']}")
                loc = row["source_url"] or prov.get("rel_path") or "(none)"
                block = (
                    f"## [{row['item_id']}] {title}\n"
                    f"- {' · '.join(meta_bits)}\n"
                    f"- source_ref: {loc}\n\n"
                    f"{excerpt}\n\n"
                )
                item_id = str(row["item_id"])
                pack_candidates.append(
                    ContextItem(
                        item_id=item_id,
                        text=block,
                        title=title,
                        source_uri=loc,
                    )
                )
                meta_by_id[item_id] = (
                    _row_to_meta(row, query=q),
                    {
                        "item_id": item_id,
                        "title": title,
                        "url": row["source_url"],
                        "connector_id": row["connector_id"],
                        "captured_at": row["captured_at"],
                        "demo": bool(prov.get("demo", False)),
                        "collection": col,
                        "section": matched_section,
                    },
                )

            if pack_candidates:
                packed = ContextPacker(
                    budget_tokens=remain_budget,
                    max_chars=max(1, remain_budget * _CHARS_PER_TOKEN * 2),
                    allow_item_truncation=True,
                    min_truncated_chars=24,
                ).pack(pack_candidates, sort_by_score=False)
                for packed_item in packed.items:
                    if f"[{packed_item.item_id}]" not in packed_item.text:
                        continue
                    body_parts.append(packed_item.text)
                    row_meta, cite = meta_by_id[packed_item.item_id]
                    selected.append(row_meta)
                    cites.append(cite)

        text = "".join(body_parts)
        if not selected:
            empty_note = (
                "_No matching evidence in scope. Sync a source or broaden filters._\n"
            )
            remain = budget - _estimate_tokens(text)
            if remain > 0:
                text += _trim_to_budget(empty_note, remain)

        text = _trim_to_budget(text, budget)
        if selected:
            kept_ids = {c["item_id"] for c in cites if f"[{c['item_id']}]" in text}
            if len(kept_ids) < len(cites):
                cites = [c for c in cites if c["item_id"] in kept_ids]
                selected = [i for i in selected if i["item_id"] in kept_ids]

        return {
            "template": "work",
            "text": text,
            "items": selected,
            "cites": cites,
            "token_estimate": _estimate_tokens(text),
            "budget_tokens": budget,
            "since_days": effective_days,
            "q": q.strip() if q and q.strip() else None,
            "source": source,
            "collection": collection,
            "item_count": len(selected),
        }
    finally:
        conn.close()


def pack(
    template: str = "work",
    budget_tokens: int | None = None,
    since_days: int | None = None,
    *,
    db_path: str | None = None,
    q: str | None = None,
    source: str | None = None,
    collection: str | None = None,
    all_time: bool = False,
) -> dict[str, Any]:
    """Compile a Pack; currently supports template='work'."""
    if template != "work":
        return {
            "error": "unknown_template",
            "template": template,
            "supported": ["work"],
        }
    days = (
        None
        if all_time
        else (int(since_days) if since_days is not None else _DEFAULT_PACK_DAYS)
    )
    return pack_work(
        budget_tokens=int(budget_tokens)
        if budget_tokens is not None
        else _DEFAULT_PACK_BUDGET,
        since_days=days,
        db_path=db_path,
        q=q,
        source=source,
        collection=collection,
        all_time=all_time,
    )


def overview(*, db_path: str | None = None) -> dict[str, Any]:
    """Local library statistics, actual ingested source states, and collections."""
    conn = open_snapshot(db_path)
    try:
        sources = [
            dict(row)
            for row in conn.execute(
                """SELECT s.source_id, s.connector_id, s.status, s.updated_at,
                          COUNT(i.item_id) AS item_count
                   FROM sources s LEFT JOIN items i ON i.source_id=s.source_id AND i.tombstone=0
                   GROUP BY s.source_id ORDER BY s.updated_at DESC"""
            )
        ]
        collections = [
            dict(row)
            for row in conn.execute(
                """SELECT collection, COUNT(*) AS item_count
                   FROM items
                   WHERE tombstone = 0 AND collection IS NOT NULL AND collection != ''
                   GROUP BY collection
                   ORDER BY item_count DESC, collection ASC"""
            )
        ]
        total, latest = conn.execute(
            "SELECT COUNT(*), MAX(ingested_at) FROM items WHERE tombstone=0"
        ).fetchone()
        demo = sum(
            bool(_provenance(row).get("demo"))
            for row in conn.execute(
                "SELECT provenance, provenance_json FROM items WHERE tombstone=0"
            )
        )
        return {
            "total": total,
            "demo_count": demo,
            "source_count": len(sources),
            "last_ingested_at": latest,
            "sources": sources,
            "collections": collections,
        }
    finally:
        conn.close()
