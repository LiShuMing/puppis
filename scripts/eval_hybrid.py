"""Evaluate frozen synthetic relevance and passage labels without model calls.

Ingestion is explicit and only creates a new fixture database. Evaluation never
modifies a source database or overwrites an existing experiment directory.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sqlite3
import statistics
import sys
import time
from contextlib import closing
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from analysis.artifacts import write_json
from application.semantic import SemanticConfig, prepare_query
from connectors.base import PullRecord
from lake.ingest import ingest_pull_records
from lake.query import read_entry, retrieve
from lake.search_config import SearchConfig
from lake.versioned_raw_store import VersionedLocalRawStore


def digest(path: Path) -> str:
    """Hash a bounded artifact or database without loading it into memory."""
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def create_fixture(corpus: Path, db: Path, raw_root: Path) -> None:
    """Create synthetic data in new paths; never reset an existing database."""
    if db.exists() or raw_root.exists():
        raise ValueError("fixture database and raw root must not exist")
    if corpus.stat().st_size > 65536:
        raise ValueError("fixture manifest exceeds 64 KiB")
    spec = json.loads(corpus.read_text())
    if not isinstance(spec.get("items"), list) or not 1 <= len(spec["items"]) <= 100:
        raise ValueError("fixture requires 1..100 items")
    records = []
    text_chars = 0
    for item in spec["items"]:
        prefix = item.get("repeat_prefix", {})
        if (
            type(prefix.get("count", 0)) is not int
            or not 0 <= prefix.get("count", 0) <= 1000
            or not isinstance(prefix.get("text", ""), str)
            or len(prefix.get("text", "")) > 1000
        ):
            raise ValueError("fixture prefix exceeds bounded expansion")
        text = prefix.get("text", "") * prefix.get("count", 0) + item["text"]
        text_chars += len(text)
        if text_chars > 1_000_000:
            raise ValueError("fixture exceeds one million characters")
        records.append(
            PullRecord(
                item_id=item["id"],
                connector_id=item.get("connector", "chatgpt_export"),
                kind=item["role"] + "_message",
                title=item["title"],
                text=text,
                raw={"text": text},
                url="https://example.invalid/hybrid/" + item["id"],
                captured_at="2026-10-01T00:00:00Z",
                provenance={
                    "author_role": item["role"],
                    "conversation_id": item["conversation"],
                    "sequence": item["sequence"],
                    "source": "agent" if item["role"] == "assistant" else "platform",
                },
            )
        )
    ingest_pull_records(records, db_path=db, raw_store=VersionedLocalRawStore(raw_root))


def ranking_metrics(ids: list[str], relevance: dict[str, int], k: int) -> dict:
    """Return graded top-k metrics; unlabelled IDs have grade zero in this suite."""
    relevant = {key for key, grade in relevance.items() if grade > 0}
    if not relevant:
        return {"recall": None, "mrr": None, "ndcg": None}
    top = ids[:k]
    recall = len(set(top) & relevant) / len(relevant)
    mrr = next((1 / n for n, key in enumerate(top, 1) if key in relevant), 0)
    dcg = sum(
        (2 ** relevance.get(key, 0) - 1) / math.log2(n + 1)
        for n, key in enumerate(top, 1)
    )
    ideal = sum(
        (2**grade - 1) / math.log2(n + 1)
        for n, grade in enumerate(sorted(relevance.values(), reverse=True)[:k], 1)
    )
    return {"recall": recall, "mrr": mrr, "ndcg": dcg / ideal}


def evidence_digest(db: Path) -> str:
    """Hash source rows, independent of optional derived index pages."""
    value = hashlib.sha256()
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        for table in ("items", "item_details"):
            for row in conn.execute(f"SELECT * FROM {table} ORDER BY item_id"):
                value.update(json.dumps(row, ensure_ascii=False).encode())
                value.update(b"\n")
    return value.hexdigest()


def compare_runs(
    before: dict, after: dict, *, allow_index_change: bool = False
) -> dict:
    """Compare outcomes only when the database, questions and budgets match."""
    identity = "evidence_snapshot_sha256" if allow_index_change else "database_sha256"
    for field in (identity, "queries_sha256", "limit", "max_chars"):
        if before[field] != after[field]:
            raise ValueError("comparison input mismatch: " + field)
    if [row["id"] for row in before["cases"]] != [row["id"] for row in after["cases"]]:
        raise ValueError("comparison case mismatch")
    return {
        "metrics_delta": {
            key: after["metrics_at_8"][key] - before["metrics_at_8"][key]
            if before["metrics_at_8"][key] is not None
            and after["metrics_at_8"][key] is not None
            else None
            for key in ("recall", "mrr", "ndcg")
        },
        "passages_delta": after["passages_passed"] - before["passages_passed"],
        "changed_rankings": [
            a["id"]
            for a, b in zip(before["cases"], after["cases"])
            if a["ranked_ids"] != b["ranked_ids"]
        ],
        "scope": "same synthetic snapshot; not real-data or performance proof",
        "derived_index_change_allowed": allow_index_change,
    }


def evaluate(
    db: Path,
    cases: Path,
    output: Path,
    *,
    config: SearchConfig | None = None,
    corpus_manifest: Path | None = None,
    semantic_config: SemanticConfig | None = None,
) -> dict:
    """Freeze inputs, metrics and source offsets for one read-only experiment."""
    if cases.stat().st_size > 65536:
        raise ValueError("query manifest exceeds 64 KiB")
    suite = json.loads(cases.read_text())
    if (
        suite.get("label_scope") != "synthetic_only"
        or not 1 <= len(suite["queries"]) <= 100
    ):
        raise ValueError("requires 1..100 synthetic labelled queries")
    for case in suite["queries"]:
        if not isinstance(case.get("relevance"), dict) or any(
            type(grade) is not int or not 0 <= grade <= 3
            for grade in case["relevance"].values()
        ):
            raise ValueError("each case requires explicit grades 0..3")
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    before = digest(db)
    rows = []
    options = {"config": config} if config is not None else {}
    for case in suite["queries"]:
        started = time.perf_counter()
        semantic_warnings = []
        if semantic_config is not None:
            options["vector_query"], semantic_warnings = prepare_query(
                case["question"], semantic_config
            )
        result = retrieve(
            case["question"],
            terms=case.get("terms"),
            source=case.get("source"),
            since_days=case.get("since_days"),
            db_path=db,
            limit=8,
            max_chars=14000,
            **options,
        )
        result["warnings"].extend(semantic_warnings)
        elapsed = (time.perf_counter() - started) * 1000
        ids = [item["item_id"] for item in result["items"]]
        offsets_valid = True
        for item in result["items"]:
            page = read_entry(
                item["item_id"],
                offset=item["excerpt_start"],
                max_chars=max(1, len(item["text"])),
                db_path=db,
            )
            offsets_valid &= page["text"] == item["text"]
        passage_checks = [
            any(i["item_id"] == key and quote in i["text"] for i in result["items"])
            for key, quote in case.get("required_quotes", {}).items()
        ]
        rows.append(
            {
                "id": case["id"],
                "category": case.get("category", "unspecified"),
                "parsed_terms": result["terms"],
                "query_analysis": result.get("query_analysis"),
                "ranked_ids": ids,
                "precision": sum(case["relevance"].get(key, 0) > 0 for key in ids)
                / len(ids)
                if ids
                else None,
                "forbidden_hits": sorted(set(ids) & set(case.get("forbidden_ids", []))),
                "metrics": ranking_metrics(ids, case["relevance"], 8),
                "empty_pass": not ids if case.get("expect_empty") else None,
                "passage_checks": passage_checks,
                "offsets_valid": offsets_valid,
                "budget_valid": len(json.dumps(result["items"], ensure_ascii=False))
                <= 14000,
                "latency_ms": elapsed,
                "warnings": result["warnings"],
                "diagnostics": result.get("diagnostics"),
            }
        )
    result = {
        "schema_version": 2,
        "label_scope": "synthetic_only; not real-data relevance proof",
        "database_sha256": before,
        "evidence_snapshot_sha256": evidence_digest(db),
        "queries_sha256": digest(cases),
        "source_sha256": digest(ROOT / "lake/retrieval.py"),
        "source_files_sha256": {
            name: digest(ROOT / name)
            for name in (
                "lake/retrieval.py",
                "lake/ranking.py",
                "lake/passages.py",
                "lake/search_config.py",
                "scripts/eval_hybrid.py",
                "lake/query_analysis.py",
                "lake/query_constraints.py",
                "lake/chinese_index.py",
                "lake/lexical_channels.py",
                "lake/chunk_index.py",
                "lake/vector_index.py",
                "lake/reranking.py",
                "analysis/local_embeddings.py",
                "application/semantic.py",
                "lake/ingest.py",
                "scripts/rebuild_chinese_index.py",
                "lake/knowledge_index.py",
                "application/retrieval.py",
            )
            if (ROOT / name).is_file()
        },
        "corpus_manifest_sha256": digest(corpus_manifest) if corpus_manifest else None,
        "config": asdict(config) if config is not None else None,
        "limit": 8,
        "max_chars": 14000,
        "metrics_at_8": {
            metric: statistics.mean(values)
            if (
                values := [
                    r["metrics"][metric]
                    for r in rows
                    if r["metrics"][metric] is not None
                ]
            )
            else None
            for metric in ("recall", "mrr", "ndcg")
        },
        "passages_passed": sum(sum(r["passage_checks"]) for r in rows),
        "passages_total": sum(len(r["passage_checks"]) for r in rows),
        "empty_cases_passed": sum(r["empty_pass"] is True for r in rows),
        "empty_cases_total": sum(r["empty_pass"] is not None for r in rows),
        "forbidden_hits": sum(len(r["forbidden_hits"]) for r in rows),
        "precision_note": "Relevant returned IDs / all returned IDs; empty outputs omitted. Closed synthetic labels only.",
        "mean_returned_precision": statistics.mean(
            r["precision"] for r in rows if r["precision"] is not None
        )
        if any(r["precision"] is not None for r in rows)
        else None,
        "offsets_valid": all(r["offsets_valid"] for r in rows),
        "budgets_valid": all(r["budget_valid"] for r in rows),
        "database_unchanged": digest(db) == before,
        "latency_note": "one local observation per case; not a performance benchmark",
        "model_calls": 0,
        "local_encoder_queries": len(rows) if semantic_config else 0,
        "semantic_config": {
            "model_dir": str(semantic_config.model_dir),
            "index": str(semantic_config.index),
            "min_score": semantic_config.min_score,
        }
        if semantic_config
        else None,
        "cases": rows,
    }
    write_json(output / "queries.json", suite)
    write_json(output / "result.json", result)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--raw-root", type=Path)
    parser.add_argument("--ingest-fixture", type=Path)
    parser.add_argument("--corpus-manifest", type=Path)
    parser.add_argument("--allow-index-change", action="store_true")
    parser.add_argument("--cases", type=Path, default=ROOT / "eval/hybrid/queries.json")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--compare",
        type=Path,
        help="baseline result.json from the same inputs and budgets",
    )
    parser.add_argument(
        "--profile",
        choices=["default", "legacy", "traced", "cjk-only"],
        default="default",
    )
    parser.add_argument(
        "--reference-time",
        help="Fixed aware ISO reference time for date-rule evaluation",
    )
    parser.add_argument("--timezone", default="Asia/Shanghai")
    parser.add_argument("--model-dir", type=Path)
    parser.add_argument("--vector-index", type=Path)
    parser.add_argument("--encoder-python", type=Path)
    parser.add_argument("--min-vector-score", type=float, default=0.65)
    parser.add_argument("--rerank", action="store_true")
    parser.add_argument("--deduplicate", action="store_true")
    parser.add_argument(
        "--semantic-mode", choices=["fallback", "fuse"], default="fallback"
    )
    args = parser.parse_args()
    if bool(args.model_dir) != bool(args.vector_index):
        parser.error("model-dir and vector-index must be provided together")
    if args.ingest_fixture:
        if args.raw_root is None:
            parser.error("fixture ingestion requires --raw-root")
        create_fixture(args.ingest_fixture, args.db, args.raw_root)
    config = SearchConfig(
        legacy=args.profile == "legacy",
        diagnostics=args.profile != "default",
        interpret_constraints=args.profile != "cjk-only",
        reference_time=args.reference_time,
        timezone=args.timezone,
        rerank=args.rerank,
        deduplicate=args.deduplicate,
        semantic_mode=args.semantic_mode,
    )
    result = evaluate(
        args.db,
        args.cases,
        args.output,
        config=config,
        corpus_manifest=args.ingest_fixture or args.corpus_manifest,
        semantic_config=SemanticConfig(
            args.model_dir,
            args.vector_index,
            args.encoder_python,
            args.min_vector_score,
        )
        if args.model_dir
        else None,
    )
    if args.compare:
        if args.compare.stat().st_size > 8 * 1024 * 1024:
            raise ValueError("comparison result exceeds 8 MiB")
        comparison = compare_runs(
            json.loads(args.compare.read_text()),
            result,
            allow_index_change=args.allow_index_change,
        )
        write_json(args.output / "comparison.json", comparison)
        print(json.dumps(comparison, indent=2))
    print(json.dumps({k: v for k, v in result.items() if k != "cases"}, indent=2))
    if not all(
        result[key] for key in ("database_unchanged", "offsets_valid", "budgets_valid")
    ):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
