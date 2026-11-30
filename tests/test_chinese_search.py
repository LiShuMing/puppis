"""Chinese recall, exact identifiers and derived-index lifecycle contracts."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from application.retrieval import retrieve_context
from connectors.base import PullRecord
from lake import chinese_index
from lake.evidence import snapshots
from lake.ingest import ingest_pull_records
from lake.knowledge_index import record_review
from lake.query import retrieve
from lake.query_analysis import analyze_query
from lake.search_config import SearchConfig
from lake.versioned_raw_store import VersionedLocalRawStore
from scripts.eval_hybrid import compare_runs, create_fixture, digest, evaluate

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "eval/hybrid-cjk/corpus.json"
CASES = ROOT / "eval/hybrid-cjk/queries.json"


@pytest.fixture
def cjk_library(tmp_path):
    db = tmp_path / "lake.db"
    create_fixture(CORPUS, db, tmp_path / "raw")
    return db


def ids(result):
    return {row["item_id"] for row in result["items"]}


def test_analysis_is_bounded_and_does_not_invent_semantics():
    result = analyze_query("昨天哪些方案不支持回滚", automatic_chinese=True)
    assert "回滚" in result.chinese
    assert "lexical_only_negation_not_interpreted" in result.warnings
    assert any("relative_time_not_inferred" in warning for warning in result.warnings)
    long = analyze_query(
        "".join(chr(0x4000 + n) for n in range(100)), automatic_chinese=True
    )
    assert len(long.chinese) == 32 and "query_features_truncated" in long.warnings
    assert not analyze_query("缓存怎么生效", automatic_chinese=False).chinese


@pytest.mark.parametrize("indexed", [False, True])
def test_bare_chinese_and_source_filters_work_without_database_writes(
    cjk_library, indexed
):
    if indexed:
        chinese_index.rebuild(cjk_library)
    before = digest(cjk_library)
    result = retrieve(
        "之前关于增量刷新的资料有哪些",
        db_path=cjk_library,
        source="notion",
        config=SearchConfig(diagnostics=True),
    )
    assert ids(result) == {"notion-refresh"}
    assert result["diagnostics"]["chinese_index"]["mode"] == (
        "bigram_index" if indexed else "bigram_scan"
    )
    assert not retrieve("增量刷新", db_path=cjk_library, since_days=0)["items"]
    assert digest(cjk_library) == before


@pytest.mark.parametrize("explicit", [False, True])
def test_identifier_boundaries_survive_chinese_prose_and_small_pools(
    cjk_library, explicit
):
    result = retrieve(
        "查找SQLTask_Case17的资料",
        db_path=cjk_library,
        terms=["SQLTask_Case17"] if explicit else None,
        config=SearchConfig(candidate_limit=1),
    )
    assert "identifier-exact" in ids(result)
    assert not ids(result) & {"identifier-near", "identifier-suffix"}
    assert not retrieve("SQLTask_Case1", db_path=cjk_library)["items"]
    assert "identifier-exact" in ids(retrieve("SQLTask_Case17.", db_path=cjk_library))


def test_index_invalidates_out_of_band_updates_and_deletions(cjk_library):
    chinese_index.rebuild(cjk_library)
    with sqlite3.connect(cjk_library) as conn:
        conn.execute(
            "UPDATE items SET title='海底火山',body='海底火山观测' WHERE item_id='cache'"
        )
    assert "cache" not in ids(retrieve("缓存", db_path=cjk_library))
    result = retrieve(
        "海底火山", db_path=cjk_library, config=SearchConfig(diagnostics=True)
    )
    assert "cache" in ids(result)
    assert result["diagnostics"]["chinese_index"]["missing_documents"] == 1
    assert "chinese_index_incomplete; missing_rows_scan_fallback" in result["warnings"]
    with sqlite3.connect(cjk_library) as conn:
        conn.execute("DELETE FROM items WHERE item_id='cache'")
    result = retrieve(
        "海底火山", db_path=cjk_library, config=SearchConfig(diagnostics=True)
    )
    assert not result["items"]
    assert result["diagnostics"]["chinese_index"]["missing_documents"] == 0


def test_ingestion_syncs_new_versions_and_reads_current_metadata(cjk_library):
    chinese_index.rebuild(cjk_library)
    record = PullRecord(
        item_id="cache",
        connector_id="notion",
        kind="assistant_message",
        title="海底火山",
        text="海底火山观测",
        raw={"text": "海底火山观测"},
        url="https://example.invalid/cache",
        captured_at="2026-10-01T00:00:00Z",
        provenance={"author_role": "assistant", "source": "agent"},
    )
    ingest_pull_records(
        [record],
        db_path=cjk_library,
        raw_store=VersionedLocalRawStore(cjk_library.parent / "raw"),
    )
    result = retrieve(
        "海底火山",
        db_path=cjk_library,
        source="notion",
        config=SearchConfig(diagnostics=True),
    )
    assert result["diagnostics"]["chinese_index"]["missing_documents"] == 0
    assert result["items"][0]["role"] == "assistant"
    assert result["items"][0]["trust_level"] == 0.5
    assert "cache" not in ids(retrieve("缓存", db_path=cjk_library))
    with sqlite3.connect(cjk_library) as conn:
        conn.execute("UPDATE items SET tombstone=1 WHERE item_id='cache'")
    assert not retrieve("海底火山", db_path=cjk_library)["items"]


def test_replace_reusing_rowid_cannot_reuse_stale_index_tokens(cjk_library):
    chinese_index.rebuild(cjk_library)
    with sqlite3.connect(cjk_library) as conn:
        cursor = conn.execute("SELECT rowid,* FROM items WHERE item_id='cache'")
        columns = [value[0] for value in cursor.description]
        row = list(cursor.fetchone())
        row[columns.index("title")] = "海底火山"
        row[columns.index("body")] = "海底火山观测"
        placeholders = ",".join("?" for _ in row)
        conn.execute(
            f"INSERT OR REPLACE INTO items ({','.join(columns)}) VALUES ({placeholders})",
            row,
        )
    assert "cache" not in ids(retrieve("缓存", db_path=cjk_library))
    assert "cache" in ids(retrieve("海底火山", db_path=cjk_library))


def test_failed_rebuild_rolls_back_and_legacy_ignores_index(cjk_library, monkeypatch):
    config = SearchConfig(legacy=True)
    before = retrieve("SQLTask_Case17", db_path=cjk_library, config=config)
    chinese_index.rebuild(cjk_library)
    assert retrieve("SQLTask_Case17", db_path=cjk_library, config=config) == before
    snapshot = digest(cjk_library)

    def fail(*args):
        raise RuntimeError("synthetic rebuild failure")

    monkeypatch.setattr(chinese_index, "sync_item", fail)
    with pytest.raises(RuntimeError, match="synthetic rebuild failure"):
        chinese_index.rebuild(cjk_library)
    assert digest(cjk_library) == snapshot
    assert "refresh" in ids(retrieve("增量刷新", db_path=cjk_library))


def test_optional_terms_evaluation_and_source_identity(cjk_library, tmp_path):
    scan = evaluate(
        cjk_library,
        CASES,
        tmp_path / "scan",
        config=SearchConfig(interpret_constraints=False),
        corpus_manifest=CORPUS,
    )
    chinese_index.rebuild(cjk_library)
    indexed = evaluate(
        cjk_library,
        CASES,
        tmp_path / "indexed",
        config=SearchConfig(interpret_constraints=False),
        corpus_manifest=CORPUS,
    )
    assert scan["corpus_manifest_sha256"] == digest(CORPUS)
    with pytest.raises(ValueError, match="database_sha256"):
        compare_runs(scan, indexed)
    comparison = compare_runs(scan, indexed, allow_index_change=True)
    assert comparison["metrics_delta"]["recall"] == 0
    assert indexed["database_unchanged"] and indexed["offsets_valid"]
    cases = {row["id"]: row for row in indexed["cases"]}
    assert not cases["full-identifier"]["forbidden_hits"]
    # Freeze the original CJK-only stage; the default constraint stage is checked separately.
    assert cases["negation"]["forbidden_hits"] == ["rollback-yes"]
    assert cases["relative-time"]["empty_pass"] is False
    changed = {**indexed, "evidence_snapshot_sha256": "different source"}
    with pytest.raises(ValueError, match="evidence_snapshot_sha256"):
        compare_runs(scan, changed, allow_index_change=True)
    assert (
        json.loads((tmp_path / "indexed/queries.json").read_text())["queries"][0].get(
            "terms"
        )
        is None
    )


def test_reviewed_knowledge_cannot_bypass_identifier_constraints(cjk_library):
    current = snapshots(cjk_library, ["identifier-exact", "identifier-near"])
    findings = []
    # Near identifiers deliberately sort first and fill the old 12-row window.
    for n in range(13):
        key = "identifier-exact" if n == 9 else "identifier-near"
        page = current[key]
        findings.append(
            {
                "statement": page["text"],
                "basis": "user_explicit",
                "confidence": "high",
                "category": "知识主题",
                "evidence": [
                    {
                        "item_id": key,
                        "quote": page["text"],
                        "version_sha256": page["version_sha256"],
                    }
                ],
            }
        )
    record_review(
        cjk_library.parent / "knowledge/index.sqlite3",
        {
            "feedback_id": "synthetic-review",
            "run_id": "test",
            "verdict": "accepted",
            "created_at": "2026-10-31T00:00:00Z",
        },
        findings,
        cjk_library,
    )
    result = retrieve_context("SQLTask_Case17", db_path=cjk_library)
    assert result["reviewed_knowledge"]
    assert {
        note["finding"]["evidence"][0]["item_id"]
        for note in result["reviewed_knowledge"]
    } == {"identifier-exact"}
    assert "identifier-near" not in ids(result)
    assert not retrieve_context("SQLTask_Case1", db_path=cjk_library)["items"]
