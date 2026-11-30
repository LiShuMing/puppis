"""Numeric vector, stale-source and fallback contracts without model downloads."""

import sqlite3
from dataclasses import replace

import pytest

from connectors.base import PullRecord
from lake import chunk_index, vector_index
from lake.ingest import ingest_pull_records
from lake.raw_store import LocalRawStore
from lake.retrieval import retrieve
from lake.search_config import SearchConfig


def library(tmp_path):
    db, index = tmp_path / "lake.db", tmp_path / "vectors.db"
    store = LocalRawStore(tmp_path / "raw")
    record = PullRecord(
        item_id="target",
        connector_id="notion",
        kind="page",
        title="资料",
        text="缓存命中后可以避免反复读取磁盘。",
        raw={},
        url=None,
        captured_at="2026-10-01T00:00:00Z",
        provenance={"source": "platform"},
    )
    ingest_pull_records([record], db_path=db, raw_store=store)
    chunk_index.rebuild(db)
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        chunks = [dict(r) for r in conn.execute("SELECT * FROM evidence_chunks_v1")]
    vector_index.write_index(index, chunks, [[1.0, 0.0]], model_identity="fixture")
    query = vector_index.VectorQuery(index, "fixture", (1.0, 0.0))
    return db, index, store, record, query


def test_vector_recalls_no_overlap_and_preserves_offsets_and_databases(tmp_path):
    db, index, _, rec, query = library(tmp_path)
    before = (db.read_bytes(), index.read_bytes())
    question = "怎样减少重复式的盘片操作"
    assert not retrieve(question, db_path=db)["items"]
    result = retrieve(
        question, db_path=db, vector_query=query, config=SearchConfig(diagnostics=True)
    )
    assert [r["item_id"] for r in result["items"]] == ["target"]
    row = result["items"][0]
    assert (
        rec.text[row["excerpt_start"] : row["excerpt_start"] + len(row["text"])]
        == row["text"]
    )
    assert before == (db.read_bytes(), index.read_bytes())


@pytest.mark.parametrize("options", [{"source": "calendar"}, {"since_days": 0}, {}])
def test_vector_respects_filters_identifiers_negation_and_time(tmp_path, options):
    db, _, _, _, query = library(tmp_path)
    question = "SQLTask_Case1" if not options else "怎样减少重复式的盘片操作"
    assert not retrieve(question, db_path=db, vector_query=query, **options)["items"]
    for question in ("哪些方案不支持回滚", "昨天关于磁盘的讨论"):
        assert not retrieve(question, db_path=db, vector_query=query)["items"]


@pytest.mark.parametrize("change", ["body", "role", "delete"])
def test_updated_or_deleted_source_cannot_use_old_vectors(tmp_path, change):
    db, _, store, rec, query = library(tmp_path)
    changed = {
        "body": {"text": "完全更新的原文"},
        "role": {"provenance": {"source": "agent", "author_role": "assistant"}},
        "delete": {"deleted": True},
    }[change]
    ingest_pull_records([replace(rec, **changed)], db_path=db, raw_store=store)
    result = retrieve("怎样减少重复式的盘片操作", db_path=db, vector_query=query)
    assert not result["items"]
    if change != "delete":
        assert any("incomplete" in w for w in result["warnings"])


@pytest.mark.parametrize("kind", ["missing", "identity", "corrupt"])
def test_bad_index_falls_back_to_lexical_without_hiding_evidence(tmp_path, kind):
    db, index, _, _, query = library(tmp_path)
    if kind == "missing":
        index.unlink()
    elif kind == "identity":
        query = replace(query, model_identity="changed")
    else:
        index.write_bytes(b"not sqlite")
    result = retrieve("缓存", db_path=db, vector_query=query)
    assert result["items"][0]["item_id"] == "target"
    assert "vector_channel_unavailable; lexical_fallback" in result["warnings"]


@pytest.mark.parametrize(
    "values", [(), (0.0, 0.0), (float("nan"),), (float("inf"),), (1.0,) * 1025]
)
def test_invalid_numeric_vectors_are_rejected(values):
    with pytest.raises(ValueError):
        vector_index.normalize(values)
