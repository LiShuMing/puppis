"""Shared context assembly for local, configured-LLM and external-agent callers."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from application import retrieval_events, semantic
from lake.db import default_db_path
from lake.knowledge_index import search_reviewed
from lake.query import retrieve
from lake.query_constraints import literal_matches
from lake.search_config import SearchConfig


def retrieve_context(
    question: str,
    *,
    terms: list[str] | None = None,
    source: str | None = None,
    since_days: int | None = None,
    limit: int = 8,
    max_chars: int = 14000,
    db_path: str | Path | None = None,
    knowledge_root: str | Path | None = None,
    config: SearchConfig | None = None,
    semantic_config: semantic.SemanticConfig | None = None,
) -> dict:
    """Combine original evidence with still-valid, explicitly accepted findings.

    Args:
        question: Natural-language question used by the shared local retriever.
        terms: Optional topic terms instead of terms derived from the question.
        source: Optional connector identifier; every source of a reviewed
            finding must match it.
        since_days: Optional source-message age cutoff, not the review's age.
        limit: Evidence page ceiling, from 1 to 20; one source may need two pages
            when its supporting quotes are far apart.
        max_chars: JSON evidence character budget, from 2000 to 20000. Reviewed
            findings and their source pages share this budget; it is not tokens
            or a bound on the complete tool response.
        db_path: Existing source database, or the configured default.
        knowledge_root: Directory containing the independent reviewed index.
        config: Local candidate-pool/fusion settings and optional diagnostics.
            Lake diagnostic selected_ids describe the raw retrieval stage; final
            assembled IDs also appear under context_assembly when enabled.

    Returns:
        The retrieval bundle with reviewed_knowledge. Reviewed findings are
        included only when all supporting pages fit the page/character limits.
        Source and reviewed databases are read-only and never seeded here.

    Raises:
        ValueError: Retrieval bounds are invalid or the source DB is missing.
    """
    started = time.monotonic()
    db = Path(db_path or default_db_path()).resolve()
    if not db.is_file():
        raise ValueError("evidence database does not exist; import a source first")
    before = db.stat()
    if config is None:
        config = replace(
            SearchConfig(),
            rerank=os.environ.get("EVIDPLANE_RERANK") == "1",
            deduplicate=os.environ.get("EVIDPLANE_DEDUPLICATE") == "1",
        )
    warnings = []
    try:
        semantic_config = semantic_config or semantic.SemanticConfig.from_environment()
    except ValueError:
        warnings.append("semantic_configuration_invalid; lexical_fallback")
    retrieval_options = {
        "terms": terms,
        "source": source,
        "since_days": since_days,
        "limit": limit,
        "max_chars": max_chars,
        "db_path": db,
        "config": config,
    }
    # Validate scope and try cheap literal evidence before paying model startup.
    # A second retrieval after encoding uses a fresh snapshot and rechecks all
    # source constraints; a read transaction is never held across model work.
    bundle = retrieve(question, **retrieval_options)
    if semantic_config is not None and not config.legacy:
        identifier = bool(bundle.get("query_analysis", {}).get("exact_identifiers"))
        lexical_available = (
            bool(bundle["items"])
            or "evidence_character_budget_reached" in bundle["warnings"]
        )
        skip = (
            identifier
            or "no_search_terms" in bundle["warnings"]
            or (
                config.semantic_mode == "fallback"
                and not config.rerank
                and lexical_available
            )
        )
        if skip:
            bundle["semantic_routing"] = (
                "skip_encoder_exact_identifier"
                if identifier
                else "skip_encoder_lexical_first"
            )
        else:
            vector_query, encoder_warnings = semantic.prepare_query(
                question, semantic_config
            )
            warnings.extend(encoder_warnings)
            if vector_query is not None:
                bundle = retrieve(
                    question, vector_query=vector_query, **retrieval_options
                )
                bundle["semantic_routing"] = "encoded_query"
    bundle["warnings"].extend(warnings)
    shadow = None
    if os.environ.get("EVIDPLANE_SHADOW") == "lexical" and semantic_config is not None:
        try:
            shadow_bundle = retrieve(
                question,
                terms=terms,
                source=source,
                since_days=since_days,
                limit=limit,
                max_chars=max_chars,
                db_path=db,
                config=config,
            )
            after = db.stat()
            shadow = {
                "status": "ok",
                "source_stat_unchanged": (before.st_mtime_ns, before.st_size)
                == (after.st_mtime_ns, after.st_size),
                "selected_ids_sha256": [
                    retrieval_events.fingerprint(i["item_id"])
                    for i in shadow_bundle["items"]
                ],
                "warnings": shadow_bundle["warnings"],
            }
        except (ValueError, sqlite3.DatabaseError, OSError):
            shadow = {"status": "failed"}
    parameters = {
        "terms": terms,
        "source": source,
        "since_days": since_days,
        "limit": limit,
        "max_chars": max_chars,
    }
    root = Path(knowledge_root or db.parent / "knowledge")
    query_analysis = bundle.get("query_analysis", {})
    constraints = bundle.get("query_constraints", {})
    required = tuple(constraints.get("required_literals", []))
    reviewed = search_reviewed(
        root / "index.sqlite3",
        db,
        question,
        bundle["terms"],
        identifiers=tuple(query_analysis.get("exact_identifiers", [])),
        phrase=query_analysis.get("literal_chinese_phrase"),
        required_literals=required,
    )
    cutoff = (
        (
            (
                datetime.fromisoformat(config.reference_time)
                if config and config.reference_time
                else datetime.now(UTC)
            )
            - timedelta(days=since_days)
        )
        if since_days is not None
        else None
    )
    start = (
        datetime.fromisoformat(constraints["captured_from"])
        if constraints.get("captured_from")
        else None
    )
    end = (
        datetime.fromisoformat(constraints["captured_before"])
        if constraints.get("captured_before")
        else None
    )

    def allowed(note: dict) -> bool:
        # A finding is usable only if every citation is within the requested scope.
        for evidence in note["sources"]:
            if source and evidence["connector_id"] != source:
                return False
            if required and not literal_matches(evidence["text"], required):
                return False
            if cutoff is not None or start is not None:
                try:
                    at = datetime.fromisoformat(evidence["captured_at"])
                    if (
                        at.tzinfo is None
                        or (cutoff is not None and at < cutoff)
                        or (start is not None and not start <= at < end)
                    ):
                        return False
                except (ValueError, TypeError):
                    return False
        return True

    reviewed = [note for note in reviewed if allowed(note)]
    bundle["reviewed_knowledge"] = []
    if not reviewed:
        if "diagnostics" in bundle:
            bundle["diagnostics"]["context_assembly"] = {
                "selected_ids": [item["item_id"] for item in bundle["items"]],
                "reviewed_knowledge_count": 0,
            }
        return retrieval_events.finish(
            bundle,
            question,
            config=config,
            started=started,
            parameters=parameters,
            shadow=shadow,
        )
    original = bundle["items"]
    items, notes = [], []

    def size(rows: list[dict], knowledge: list[dict]) -> int:
        return len(
            json.dumps(
                {"items": rows, "reviewed_knowledge": knowledge}, ensure_ascii=False
            )
        )

    for note in reviewed:
        additions = []
        for cite, page in zip(note["finding"]["evidence"], note["sources"]):
            # Source ID alone cannot deduplicate two distant quotes on that source.
            if any(
                i["item_id"] == page["item_id"]
                and cite["quote"] in i["text"]
                and i.get("version_sha256") == cite["version_sha256"]
                for i in items + additions
            ):
                continue
            start = max(0, page["text"].index(cite["quote"]) - 120)
            additions.append(
                {
                    **page,
                    "text": page["text"][start : start + 700],
                    "excerpt_start": start,
                    "selection_reason": "reviewed_source",
                }
            )
        public_note = {k: v for k, v in note.items() if k != "sources"}
        # Admit the note and all its pages together, never an unsupported summary.
        if (
            len(items + additions) <= limit
            and size(items + additions, notes + [public_note]) <= max_chars
        ):
            items.extend(additions)
            notes.append(public_note)
    for item in original:
        if len(items) >= limit:
            break
        if (
            item["item_id"] not in {i["item_id"] for i in items}
            and size(items + [item], notes) <= max_chars
        ):
            items.append(item)
    bundle.update(
        items=items,
        count=len(items),
        reviewed_knowledge=notes,
        evidence_chars=size(items, notes),
    )
    if "diagnostics" in bundle:
        bundle["diagnostics"]["context_assembly"] = {
            "selected_ids": [item["item_id"] for item in items],
            "reviewed_knowledge_count": len(notes),
        }
    return retrieval_events.finish(
        bundle,
        question,
        config=config,
        started=started,
        parameters=parameters,
        shadow=shadow,
    )
