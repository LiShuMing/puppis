"""Literal predicate and calendar-window rules with fixed clocks and source scope."""

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from application.retrieval import retrieve_context
from connectors.base import PullRecord
from lake.evidence import snapshots
from lake.ingest import ingest_pull_records
from lake.knowledge_index import record_review
from lake.query import retrieve
from lake.query_constraints import literal_matches, parse_constraints
from lake.raw_store import LocalRawStore
from lake.search_config import SearchConfig
from scripts.eval_hybrid import create_fixture, evaluate

ROOT = Path(__file__).resolve().parents[1]
NOW = "2026-10-31T12:00:00+00:00"
CONFIG = SearchConfig(reference_time=NOW)


@pytest.mark.parametrize(
    "now", ["2026-11-02T00:30:00-05:00", "2026-03-09T00:30:00-04:00"]
)
def test_rolling_days_preserve_elapsed_duration_across_dst(now):
    constraints = parse_constraints(
        "最近1天的资料", reference_time=now, timezone="America/New_York"
    )
    assert datetime.fromisoformat(constraints.captured_before) - datetime.fromisoformat(
        constraints.captured_from
    ) == timedelta(hours=24)


@pytest.mark.parametrize(
    "word,start,end",
    [
        ("昨天", "2026-10-29T16:00:00+00:00", "2026-10-30T16:00:00+00:00"),
        ("今天", "2026-10-30T16:00:00+00:00", "2026-10-31T16:00:00+00:00"),
        ("前天", "2026-10-28T16:00:00+00:00", "2026-10-29T16:00:00+00:00"),
        ("本周", "2026-10-25T16:00:00+00:00", "2026-11-01T16:00:00+00:00"),
        ("上周", "2026-10-18T16:00:00+00:00", "2026-10-25T16:00:00+00:00"),
        ("本月", "2026-09-30T16:00:00+00:00", "2026-10-31T16:00:00+00:00"),
        ("上个月", "2026-08-31T16:00:00+00:00", "2026-09-30T16:00:00+00:00"),
        ("最近7天", "2026-10-24T12:00:00+00:00", NOW),
    ],
)
def test_half_open_calendar_windows(word, start, end):
    result = parse_constraints(word + "增量刷新", reference_time=NOW)
    assert (result.captured_from, result.captured_before) == (start, end)


def test_leap_year_year_boundary_and_dst():
    leap = parse_constraints("上个月", reference_time="2024-03-01T00:00:00+08:00")
    assert leap.captured_from.startswith("2024-01-31T16")
    assert leap.captured_before.startswith("2024-02-29T16")
    year = parse_constraints(
        "上个月", reference_time="2026-01-01T00:00:00Z", timezone="UTC"
    )
    assert year.captured_from.startswith("2025-12-01")
    dst = parse_constraints(
        "昨天", reference_time="2026-03-09T12:00:00Z", timezone="America/New_York"
    )
    assert datetime.fromisoformat(dst.captured_before) - datetime.fromisoformat(
        dst.captured_from
    ) == timedelta(hours=23)


def test_literal_negation_is_conservative():
    result = parse_constraints("哪些方案不支持回滚", reference_time=NOW)
    assert result.required_literals == ("不支持回滚",)
    assert literal_matches("方案甲不支持回滚。", result.required_literals)
    assert not literal_matches("方案乙支持回滚。", result.required_literals)
    assert not literal_matches("方案乙并非不支持回滚。", result.required_literals)
    assert not parse_constraints(
        "哪些方案并非不支持回滚", reference_time=NOW
    ).required_literals
    assert not parse_constraints(
        "昨天和今天有哪些讨论", reference_time=NOW
    ).captured_from
    assert not parse_constraints("最近999天", reference_time=NOW).captured_from
    for query in ("昨天之前", "不是昨天", "本周二", "上个月末"):
        assert not parse_constraints(query, reference_time=NOW).captured_from
    with pytest.raises(ValueError, match="timezone"):
        SearchConfig(reference_time="2026-10-31T12:00:00")


def test_filters_precede_small_candidate_pool_and_context_cannot_bypass(tmp_path):
    rec = PullRecord(
        item_id="negative",
        connector_id="notion",
        kind="user_message",
        title="方案甲",
        url=None,
        captured_at="2026-10-30T12:00:00Z",
        text="方案甲不支持回滚。",
        raw={},
        provenance={"author_role": "user", "conversation_id": "one", "sequence": 0},
    )
    rows = [
        replace(
            rec,
            item_id=f"positive-{n}",
            text="方案乙支持回滚。",
            provenance={
                "author_role": "assistant",
                "conversation_id": "one",
                "sequence": n + 1,
            },
        )
        for n in range(15)
    ]
    rows += [
        rec,
        replace(rec, item_id="double", text="方案丙并非不支持回滚。"),
        replace(rec, item_id="too-old", captured_at="2026-10-29T15:59:59Z"),
        replace(rec, item_id="next-day", captured_at="2026-10-30T16:00:00Z"),
    ]
    db = tmp_path / "lake.db"
    ingest_pull_records(rows, db_path=db, raw_store=LocalRawStore(tmp_path / "raw"))
    before = db.read_bytes()
    result = retrieve(
        "昨天哪些方案不支持回滚", db_path=db, config=replace(CONFIG, candidate_limit=1)
    )
    assert {row["item_id"] for row in result["items"]} == {"negative"}
    assert "不支持回滚" in result["items"][0]["text"]
    assert not retrieve(
        "昨天哪些方案不支持回滚", since_days=0, db_path=db, config=CONFIG
    )["items"]
    assert db.read_bytes() == before


def test_reviewed_knowledge_does_not_bypass_time_or_predicate(tmp_path):
    rec = PullRecord(
        item_id="negative",
        connector_id="notion",
        kind="user_message",
        title="方案甲",
        url=None,
        captured_at="2026-10-30T12:00:00Z",
        text="方案甲不支持回滚。",
        raw={},
        provenance={"author_role": "user"},
    )
    rows = [
        rec,
        replace(rec, item_id="old", captured_at="2026-10-01T00:00:00Z"),
        replace(rec, item_id="positive", text="方案乙支持回滚。"),
    ]
    db = tmp_path / "lake.db"
    ingest_pull_records(rows, db_path=db, raw_store=LocalRawStore(tmp_path / "raw"))
    current = snapshots(db, [row.item_id for row in rows])
    findings = [
        {
            "statement": row.text,
            "basis": "user_explicit",
            "confidence": "high",
            "category": "知识主题",
            "evidence": [
                {
                    "item_id": row.item_id,
                    "quote": row.text,
                    "version_sha256": current[row.item_id]["version_sha256"],
                }
            ],
        }
        for row in rows
    ]
    record_review(
        tmp_path / "knowledge/index.sqlite3",
        {
            "feedback_id": "synthetic",
            "run_id": "synthetic",
            "verdict": "accepted",
            "created_at": NOW,
        },
        findings,
        db,
    )
    result = retrieve_context("昨天哪些方案不支持回滚", db_path=db, config=CONFIG)
    assert {row["item_id"] for row in result["items"]} == {"negative"}
    assert result["reviewed_knowledge"]


def test_frozen_negation_and_time_labels_pass_without_changing_inputs(tmp_path):
    corpus = ROOT / "eval/hybrid-cjk/corpus.json"
    cases = ROOT / "eval/hybrid-cjk/queries.json"
    original = cases.read_bytes()
    db = tmp_path / "lake.db"
    create_fixture(corpus, db, tmp_path / "raw")
    result = evaluate(
        db, cases, tmp_path / "rules", config=CONFIG, corpus_manifest=corpus
    )
    outcomes = {row["id"]: row for row in result["cases"]}
    assert not outcomes["negation"]["forbidden_hits"]
    assert outcomes["relative-time"]["empty_pass"]
    assert original == cases.read_bytes()
    assert (
        result["database_unchanged"]
        and result["offsets_valid"]
        and result["budgets_valid"]
    )
