"""Regression tests for puppis integration with norma storage and retrieval primitives."""

from __future__ import annotations

import sqlite3

import pytest
from norma.retrieval import fuse_channels, normalize_cjk_for_fts
from norma.security import Redactor

from lake import db, search_index, vector_index


def test_connect_applies_norma_pragmas(tmp_path):
    db_path = tmp_path / "pragmas.db"
    conn = db.connect(db_path)
    try:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] >= 5000
        assert conn.execute("PRAGMA temp_store").fetchone()[0] == 2
    finally:
        conn.close()


def test_open_backend_exposes_norma_bulk_read_lane(tmp_path):
    db_path = tmp_path / "backend.db"
    conn = db.connect(db_path)
    db.init_db(conn)
    conn.close()

    with db.open_backend(db_path) as backend:
        assert backend.capabilities().supports_fts is True
        with backend.bulk_read() as ro_conn, pytest.raises(sqlite3.OperationalError):
            ro_conn.execute("DELETE FROM items")


def test_normalize_for_fts_delegates_to_norma_bigram_mode():
    sample = "增量物化视图与 SQLTask_Case17 测试"
    assert search_index.normalize_for_fts(sample) == normalize_cjk_for_fts(
        sample, mode="bigram"
    )


def test_vector_normalize_preserves_value_error_contract():
    unit = vector_index.normalize([3.0, 4.0])
    assert unit == pytest.approx((0.6, 0.8))
    for bad in ([], [0.0, 0.0], [float("nan"), 1.0], [True, 1.0]):
        with pytest.raises(ValueError):
            vector_index.normalize(bad)


def test_ranking_snippet_and_redaction_use_norma_directly():
    fused = {hit.doc_id: hit for hit in fuse_channels({"fts": ["a", "b", "a"], "vec": ["b", "c"]})}
    assert next(iter(fused.keys())) == "b"
    assert fused["a"].channel_ranks["fts"] == 1

    snippet = search_index.make_snippet("---\ntitle: t\n---\n\nAlpha 增量刷新说明", "增量刷新", 24)
    assert "增量刷新" in snippet
    assert "---" not in snippet

    masked = Redactor().redact_text(
        "Bearer tok_secret_1234567890 exact-val",
        extra_secrets=("exact-val",),
        replacement="[REDACTED_SECRET]",
    )
    assert "tok_secret_1234567890" not in masked
    assert "exact-val" not in masked
    assert "[REDACTED_SECRET]" in masked


def test_query_token_estimate_and_rerank_dedup_delegate_to_norma():
    from norma.context import estimate_tokens

    from lake import query, reranking

    sample = "混合 CJK 与 ASCII 文本 token 预算 12345"
    assert query._estimate_tokens(sample) == estimate_tokens(sample)
    assert query._estimate_tokens(query._trim_to_budget(sample, 6)) <= 6

    row = {
        "provenance_json": '{"conversation_id": "c1", "author_role": "user"}',
        "source_body_length": 5,
        "body": "hello",
        "source_title_length": 1,
        "title": "t",
        "connector_id": "chat",
        "captured_at": "2026-12-19T00:00:00Z",
    }
    kept, dups = reranking.deduplicate(["a", "b"], {"a": row, "b": row})
    assert kept == ["a"] and dups == {"b": "a"}
