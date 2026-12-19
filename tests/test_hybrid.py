"""Frozen retrieval witnesses, bounded diagnostics and literal passage contracts."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from norma.retrieval import fuse_channels

from application.retrieval import retrieve_context
from lake.passages import select_excerpt
from lake.query import retrieve
from lake.search_config import SearchConfig
from scripts.eval_hybrid import compare_runs, create_fixture, evaluate, ranking_metrics

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def library(tmp_path):
    db = tmp_path / "lake.db"
    create_fixture(ROOT / "eval/hybrid/corpus.json", db, tmp_path / "raw")
    return db


def test_rrf_counts_one_vote_per_channel_and_keeps_channels_explainable():
    fused = {
        hit.doc_id: hit
        for hit in fuse_channels({"words": ["a", "a", "b"], "other": ["b", "a"]}, rrf_k=60)
    }
    assert fused["a"].score == pytest.approx(1 / 61 + 1 / 62)
    assert fused["a"].score == fused["b"].score
    assert fused["b"].channel_ranks["words"] == 2
    assert fused["a"].channel_contributions["other"] == pytest.approx(1 / 62)


@pytest.mark.parametrize(
    "options",
    [
        {"candidate_limit": 101},
        {"candidate_limit": True},
        {"rank_constant": 0},
        {"diagnostics": 1},
    ],
)
def test_search_config_rejects_unbounded_or_ambiguous_values(options):
    with pytest.raises(ValueError):
        SearchConfig(**options)


def test_passage_prefers_joint_late_hits_without_rewriting_source():
    target = "目标结论：聚合与刷新需要一起验证等价性。"
    text = "聚合背景，没有具体结论。" * 300 + target
    start, excerpt = select_excerpt(text, ["聚合", "刷新", "等价性"])
    assert target in excerpt and start > 0
    assert text[start : start + len(excerpt)] == excerpt
    assert len(excerpt) <= 1600


def test_passage_offsets_use_original_unicode_coordinates():
    text = "Straße " * 500 + "OffsetProbe 是原文。" + "结束。" * 100
    start, excerpt = select_excerpt(text, ["OffsetProbe"])
    assert start > 0 and "OffsetProbe 是原文。" in excerpt
    assert text[start : start + len(excerpt)] == excerpt


def test_candidate_pool_is_independent_of_final_output_limit(library):
    config = SearchConfig(candidate_limit=3, diagnostics=True)
    small = retrieve(
        "SQL 聚合", terms=["SQL", "聚合"], db_path=library, limit=1, config=config
    )
    large = retrieve(
        "SQL 聚合", terms=["SQL", "聚合"], db_path=library, limit=8, config=config
    )
    a, b = small["diagnostics"], large["diagnostics"]
    assert a["candidates"] == b["candidates"]
    assert a["channels"]["fts_bm25"]["count"] == 3
    assert a["channels"]["chinese_substring"]["count"] == 3
    assert a["selected_ids"] != b["selected_ids"]
    assert len(json.dumps(small["items"], ensure_ascii=False)) <= 14000
    assert '"text":' not in json.dumps(a)
    assert "diagnostics" not in retrieve("SQL", db_path=library)


@pytest.mark.parametrize("error", ["interrupted", "synthetic broken database"])
def test_diagnostics_distinguish_partial_results_from_database_errors(
    library, monkeypatch, error
):
    original = sqlite3.connect

    class FaultyConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if "instr(i.body" in sql:
                raise sqlite3.OperationalError(error)
            return super().execute(sql, parameters)

    monkeypatch.setattr(
        sqlite3,
        "connect",
        lambda *args, **kw: original(*args, factory=FaultyConnection, **kw),
    )
    config = SearchConfig(diagnostics=True)
    if error != "interrupted":
        with pytest.raises(sqlite3.OperationalError, match="broken database"):
            retrieve("SQL 聚合", terms=["SQL", "聚合"], db_path=library, config=config)
        return
    result = retrieve("SQL 聚合", terms=["SQL", "聚合"], db_path=library, config=config)
    assert result["count"] > 0
    assert not result["diagnostics"]["complete"]
    assert result["diagnostics"]["channels"]["chinese_substring"]["status"] == "timeout"
    assert "retrieval_deadline_reached; partial_candidates" in result["warnings"]


def test_context_assembly_reports_actual_selected_ids(library):
    result = retrieve_context(
        "SQL", db_path=library, config=SearchConfig(diagnostics=True)
    )
    assert result["diagnostics"]["context_assembly"]["selected_ids"] == [
        i["item_id"] for i in result["items"]
    ]


def test_evaluation_reproduces_legacy_and_compares_same_snapshot(library, tmp_path):
    cases = ROOT / "eval/hybrid/queries.json"
    before = library.read_bytes()
    baseline = evaluate(
        library, cases, tmp_path / "baseline", config=SearchConfig(legacy=True)
    )
    candidate = evaluate(library, cases, tmp_path / "candidate", config=SearchConfig())
    comparison = compare_runs(baseline, candidate)
    assert comparison["metrics_delta"] == {"recall": 0, "mrr": 0, "ndcg": 0}
    assert comparison["passages_delta"] == 1
    assert candidate["passages_passed"] == candidate["passages_total"] == 2
    assert candidate["offsets_valid"] and candidate["budgets_valid"]
    assert candidate["database_unchanged"] and library.read_bytes() == before
    with pytest.raises(FileExistsError):
        evaluate(library, cases, tmp_path / "baseline")
    with pytest.raises(ValueError, match="database_sha256"):
        compare_runs(baseline, {**candidate, "database_sha256": "different"})


def test_ranking_metrics_respect_order_grades_and_negative_cases():
    assert ranking_metrics(["b", "a"], {"a": 2, "b": 1}, 2) == pytest.approx(
        {"recall": 1, "mrr": 1, "ndcg": 0.79670758099}
    )
    assert ranking_metrics(["noise", "a"], {"a": 2, "b": 1}, 2)["mrr"] == 0.5
    assert ranking_metrics([], {}, 8) == {"recall": None, "mrr": None, "ndcg": None}
