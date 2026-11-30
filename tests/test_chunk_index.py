"""Chunk identity, invalidation and literal parent-page recovery contracts."""

import sqlite3
from dataclasses import replace

import pytest

from connectors.base import PullRecord
from lake import chunk_index
from lake.evidence import snapshots
from lake.ingest import ingest_pull_records
from lake.query import read_entry, retrieve
from lake.raw_store import LocalRawStore
from lake.search_config import SearchConfig


def make_library(tmp_path):
    db = tmp_path / "lake.db"
    store = LocalRawStore(tmp_path / "raw")
    text = (
        "🙂中文背景。" * 3000 + "specialneedle recoverygoal 原文定位。" + "尾部。" * 100
    )
    rec = PullRecord(
        item_id="long",
        connector_id="notion",
        kind="page",
        title="Long evidence",
        url=None,
        captured_at="2026-10-30T00:00:00Z",
        text=text,
        raw={"text": text},
        provenance={"source": "platform", "author_role": "user"},
    )
    ingest_pull_records([rec], db_path=db, raw_store=store)
    return db, store, rec


def test_chunk_ids_offsets_and_parent_window_are_literal(tmp_path):
    db, _, rec = make_library(tmp_path)
    result = chunk_index.rebuild(db)
    assert result["chunks"] > 1
    version = snapshots(db, ["long"])["long"]["version_sha256"]
    with sqlite3.connect(db) as conn:
        rows = conn.execute(
            "SELECT chunk_id,version_sha256,start,end,text FROM evidence_chunks_v1 ORDER BY start"
        ).fetchall()
    assert len({row[0] for row in rows}) == len(rows)
    assert all(
        row[1] == version and rec.text[row[2] : row[3]] == row[4] for row in rows
    )
    assert rows[0][2] == 0 and rows[-1][3] == len(rec.text)
    before = db.read_bytes()
    result = retrieve(
        "specialneedle recoverygoal", db_path=db, config=SearchConfig(diagnostics=True)
    )
    item = result["items"][0]
    assert item["matched_chunk"]["version_sha256"] == version
    assert "specialneedle recoverygoal" in item["text"]
    page = read_entry(
        item["item_id"],
        offset=item["excerpt_start"],
        max_chars=len(item["text"]),
        db_path=db,
    )
    assert page["text"] == item["text"] and db.read_bytes() == before
    assert (
        result["diagnostics"]["chinese_index"]["chunks"]["candidate_unit"]
        == "chunks_before_parent_dedup"
    )


def test_ingestion_rebuilds_chunk_versions_and_explicit_delete_invalidates(tmp_path):
    db, store, rec = make_library(tmp_path)
    chunk_index.rebuild(db)
    with sqlite3.connect(db) as conn:
        previous = {
            row[0] for row in conn.execute("SELECT chunk_id FROM evidence_chunks_v1")
        }
    ingest_pull_records(
        [replace(rec, provenance={"source": "agent", "author_role": "assistant"})],
        db_path=db,
        raw_store=store,
    )
    with sqlite3.connect(db) as conn:
        current = {
            row[0] for row in conn.execute("SELECT chunk_id FROM evidence_chunks_v1")
        }
    assert not current & previous
    ingest_pull_records([replace(rec, deleted=True)], db_path=db, raw_store=store)
    with sqlite3.connect(db) as conn:
        assert (
            conn.execute("SELECT count(*) FROM evidence_chunks_v1").fetchone()[0] == 0
        )
    assert not retrieve("specialneedle", db_path=db)["items"]


@pytest.mark.parametrize("mutation", ["body", "role", "delete", "replace"])
def test_out_of_band_changes_cannot_reuse_stale_chunks(tmp_path, mutation):
    db, _, _ = make_library(tmp_path)
    chunk_index.rebuild(db)
    with sqlite3.connect(db) as conn:
        if mutation == "body":
            conn.execute("UPDATE items SET body='Fresh text' WHERE item_id='long'")
        elif mutation == "role":
            conn.execute(
                "UPDATE item_details SET provenance_json='{}' WHERE item_id='long'"
            )
        elif mutation == "delete":
            conn.execute("DELETE FROM items WHERE item_id='long'")
        else:
            columns = [r[1] for r in conn.execute("PRAGMA table_info(items)")]
            values = list(
                conn.execute("SELECT * FROM items WHERE item_id='long'").fetchone()
            )
            values[columns.index("body")] = "Fresh replacement"
            conn.execute(
                f"INSERT OR REPLACE INTO items({','.join(columns)}) VALUES({','.join('?' for _ in columns)})",
                values,
            )
        assert (
            conn.execute("SELECT count(*) FROM evidence_chunks_v1").fetchone()[0] == 0
        )
    result = retrieve("specialneedle", db_path=db)
    assert all("matched_chunk" not in item for item in result["items"])
    if mutation != "delete":
        assert (
            "chunk_index_incomplete; whole_message_lexical_fallback"
            in result["warnings"]
        )


def test_failed_chunk_rebuild_rolls_back_and_missing_db_is_not_created(
    tmp_path, monkeypatch
):
    db, _, _ = make_library(tmp_path)
    chunk_index.rebuild(db)
    before = db.read_bytes()

    def fail(*args):
        raise RuntimeError("synthetic rebuild failed")

    monkeypatch.setattr(chunk_index, "sync_item", fail)
    with pytest.raises(RuntimeError, match="synthetic"):
        chunk_index.rebuild(db)
    assert db.read_bytes() == before
    with pytest.raises(sqlite3.OperationalError):
        chunk_index.rebuild(tmp_path / "missing.db")
    assert not (tmp_path / "missing.db").exists()


def test_chunk_configuration_bounds_and_complete_unicode_spans():
    for config in (chunk_index.ChunkConfig(100, 0), chunk_index.ChunkConfig(100, 99)):
        text = "🙂中a" * 100
        spans = chunk_index.windows(text, config)
        assert spans[-1][1] == len(text)
        assert all(0 <= start <= end <= len(text) for start, end in spans)
    assert chunk_index.windows("", chunk_index.ChunkConfig()) == [(0, 0)]
    with pytest.raises(ValueError):
        chunk_index.ChunkConfig(100, 100)


def test_deep_match_and_largest_configured_chunk_return_actual_hit(tmp_path):
    db, store, rec = make_library(tmp_path)
    text = "无关背景。" * 45000 + "specialneedle recoverygoal 深处的原文。"
    ingest_pull_records(
        [replace(rec, text=text, raw={"text": text})], db_path=db, raw_store=store
    )
    chunk_index.rebuild(db, config=chunk_index.ChunkConfig(2000, 120))
    result = retrieve("specialneedle recoverygoal", db_path=db)
    assert "specialneedle recoverygoal" in result["items"][0]["text"]
    item = result["items"][0]
    assert item["excerpt_start"] > 200000
    assert (
        text[item["excerpt_start"] : item["excerpt_start"] + len(item["text"])]
        == item["text"]
    )


def test_frozen_passage_quotes_survive_chunk_candidate_fusion(tmp_path):
    from pathlib import Path

    from scripts.eval_hybrid import create_fixture, evaluate

    root = Path(__file__).resolve().parents[1]
    db = tmp_path / "fixture.db"
    corpus = root / "eval/hybrid/corpus.json"
    cases = root / "eval/hybrid/queries.json"
    create_fixture(corpus, db, tmp_path / "raw")
    chunk_index.rebuild(db)
    result = evaluate(db, cases, tmp_path / "result", corpus_manifest=corpus)
    assert result["passages_passed"] == result["passages_total"] == 2
    assert result["metrics_at_8"]["recall"] == 1
    assert result["forbidden_hits"] == 0
