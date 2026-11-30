"""Fixed pools, role-safe duplicate handling and explicit operational events."""

import json
import sqlite3
from dataclasses import replace

from application import retrieval, semantic
from connectors.base import PullRecord
from lake import chunk_index, vector_index
from lake.ingest import ingest_pull_records
from lake.raw_store import LocalRawStore
from lake.reranking import rerank
from lake.retrieval import read_entry, retrieve
from lake.search_config import SearchConfig


def library(tmp_path):
    db, store = tmp_path / "lake.db", LocalRawStore(tmp_path / "raw")
    record = PullRecord(
        item_id="good",
        connector_id="notion",
        kind="page",
        title="cache record",
        text="cache keyword useful",
        raw={},
        url=None,
        captured_at="2026-10-01T00:00:00Z",
        provenance={
            "source": "platform",
            "conversation_id": "same",
            "author_role": "user",
        },
    )
    ingest_pull_records(
        [record, replace(record, item_id="bad", text="cache keyword distractor")],
        db_path=db,
        raw_store=store,
    )
    chunk_index.rebuild(db)
    return db, store, record


def test_rerank_cannot_expand_or_drop_fixed_pool_on_low_score(tmp_path):
    db, _, _ = library(tmp_path)
    index = tmp_path / "vectors.db"
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        chunks = [
            dict(row)
            for row in conn.execute("SELECT * FROM evidence_chunks_v1 ORDER BY item_id")
        ]
    vector_index.write_index(
        index, chunks, [[0.0, 1.0], [1.0, 0.0]], model_identity="fixture"
    )
    query = vector_index.VectorQuery(index, "fixture", (1.0, 0.0))
    before = retrieve("cache keyword", db_path=db, vector_query=query)
    assert {i["item_id"] for i in before["items"]} == {"good", "bad"}
    after = retrieve(
        "cache keyword",
        db_path=db,
        vector_query=query,
        config=SearchConfig(rerank=True, diagnostics=True),
    )
    assert [i["item_id"] for i in after["items"]] == ["good", "bad"]
    trace = after["diagnostics"]["reranking"]
    assert set(trace["pool"]) == {"good", "bad"} and trace["rejected"] == []
    assert trace["below_recall_threshold"] == ["bad"]


def test_duplicates_do_not_collapse_roles_times_or_conversations(tmp_path):
    db, store, rec = library(tmp_path)
    ingest_pull_records(
        [
            replace(rec, item_id="clone"),
            replace(
                rec,
                item_id="assistant",
                provenance={**rec.provenance, "author_role": "assistant"},
            ),
            replace(
                rec,
                item_id="other",
                provenance={**rec.provenance, "conversation_id": "other"},
            ),
            replace(rec, item_id="later", captured_at="2026-10-02T00:00:00Z"),
        ],
        db_path=db,
        raw_store=store,
    )
    result = retrieve(
        "cache keyword",
        db_path=db,
        config=SearchConfig(deduplicate=True, diagnostics=True),
    )
    ids = {i["item_id"] for i in result["items"]}
    assert len(ids & {"good", "clone"}) == 1
    assert {"assistant", "other", "later"} <= ids
    assert len(result["diagnostics"]["duplicates"]) == 1


def test_reranker_without_model_warns_and_preserves_rrf(tmp_path):
    db, _, _ = library(tmp_path)
    base = retrieve("cache keyword", db_path=db)
    result = retrieve("cache keyword", db_path=db, config=SearchConfig(rerank=True))
    assert result["items"] == base["items"]
    assert "reranking_unavailable; rrf_fallback" in result["warnings"]


def test_empty_reranking_pool_retains_diagnostic_contract(tmp_path):

    with sqlite3.connect(":memory:") as conn:
        ordered, trace = rerank(conn, [], limit=40, threshold=0.55)
    assert ordered == [] and trace["method"] == "local_biencoder_max_chunk_cosine_v1"


def test_opt_in_event_contains_versions_and_hashes_but_no_plaintext(
    tmp_path, monkeypatch
):
    db, _, _ = library(tmp_path)
    event_path = tmp_path / "events.jsonl"
    monkeypatch.setenv("EVIDPLANE_RETRIEVAL_EVENTS", str(event_path))
    before = db.read_bytes()
    result = retrieval.retrieve_context("cache keyword", db_path=db)
    event = json.loads(event_path.read_text())
    assert event["event_id"] == result["retrieval_event"]["event_id"]
    assert "cache keyword" not in event_path.read_text()
    assert "useful" not in event_path.read_text()
    assert event_path.stat().st_mode & 0o777 == 0o600
    for row in result["items"]:
        assert (
            row["version_sha256"]
            == read_entry(row["item_id"], db_path=db)["version_sha256"]
        )
    assert db.read_bytes() == before


def test_event_write_failure_does_not_hide_retrieval(tmp_path, monkeypatch):
    db, _, _ = library(tmp_path)
    path = tmp_path / "events.jsonl"
    path.write_text("")
    path.chmod(0o644)
    monkeypatch.setenv("EVIDPLANE_RETRIEVAL_EVENTS", str(path))
    result = retrieval.retrieve_context("cache keyword", db_path=db)
    assert result["items"]
    assert "retrieval_event_write_failed" in result["warnings"]
    assert path.read_text() == ""


def test_shadow_failure_and_bad_configuration_leave_primary_unchanged(
    tmp_path, monkeypatch
):
    db, _, _ = library(tmp_path)
    monkeypatch.setenv("EVIDPLANE_SEMANTIC", "1")
    invalid = retrieval.retrieve_context("cache keyword", db_path=db)
    assert (
        invalid["items"]
        and "semantic_configuration_invalid; lexical_fallback" in invalid["warnings"]
    )
    monkeypatch.setenv("EVIDPLANE_SHADOW", "lexical")
    monkeypatch.setattr(semantic, "prepare_query", lambda *args: (None, []))
    original = retrieval.retrieve
    calls = []

    def fail_second(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise ValueError("shadow failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(retrieval, "retrieve", fail_second)
    result = retrieval.retrieve_context(
        "cache keyword",
        db_path=db,
        semantic_config=semantic.SemanticConfig(tmp_path, tmp_path / "index"),
    )
    assert result["items"] == invalid["items"]
    assert result["retrieval_metadata"]["shadow"] == {"status": "failed"}


def test_lexical_hits_and_exact_identifiers_do_not_start_encoder(tmp_path, monkeypatch):
    db, _, _ = library(tmp_path)

    def forbidden(*args):
        raise AssertionError("encoder must not start for this route")

    monkeypatch.setattr(semantic, "prepare_query", forbidden)
    config = semantic.SemanticConfig(tmp_path, tmp_path / "missing-vector.db")
    found = retrieval.retrieve_context(
        "cache keyword", db_path=db, semantic_config=config
    )
    assert found["items"] and found["semantic_routing"] == "skip_encoder_lexical_first"
    missing = retrieval.retrieve_context(
        "SQLTask_Case19",
        db_path=db,
        semantic_config=config,
        config=SearchConfig(rerank=True),
    )
    assert (
        not missing["items"]
        and missing["semantic_routing"] == "skip_encoder_exact_identifier"
    )
