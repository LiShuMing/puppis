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


def test_rerank_translates_norma_provider_error_to_value_error(tmp_path):
    from contextlib import closing

    from lake import reranking

    db_path = tmp_path / "rerank_nan.db"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "CREATE TABLE evidence_chunks_v1(chunk_id TEXT, item_id TEXT, version_sha256 TEXT)"
        )
        conn.execute("INSERT INTO evidence_chunks_v1 VALUES('c1', 'a', 'v1')")
        conn.execute("ATTACH DATABASE ':memory:' AS semantic")
        conn.execute(
            "CREATE TABLE semantic.vectors(chunk_id TEXT, item_id TEXT, version TEXT, values_blob BLOB)"
        )
        conn.execute("INSERT INTO semantic.vectors VALUES('c1', 'a', 'v1', X'00')")
        conn.create_function("vector_cosine", 1, lambda _blob: float("inf"))
        with pytest.raises(ValueError, match="non-finite"):
            reranking.rerank(conn, ["a"], limit=10, threshold=0.5)

        # SQLite coerces NaN UDF results to NULL; GuardedReranker wraps the TypeError in ProviderError.
        conn.create_function("vector_cosine", 1, lambda _blob: float("nan"))
        with pytest.raises(ValueError, match="reranker failed"):
            reranking.rerank(conn, ["a"], limit=10, threshold=0.5)


def test_pack_work_skips_truncated_item_missing_cite_header(tmp_path):
    from connectors.base import PullRecord
    from lake import query
    from lake.ingest import ingest_pull_records
    from lake.raw_store import LocalRawStore

    db_path = tmp_path / "tight_pack.db"
    store = LocalRawStore(tmp_path / "raw")
    long_id = "md_" + "a" * 32
    records = [
        PullRecord(
            item_id="short_1",
            connector_id="local_md",
            kind="markdown",
            title="First note",
            url=None,
            captured_at="2026-12-19T00:00:00+00:00",
            text="First note body with enough words to consume most of the small token budget.",
            raw={"id": "short_1"},
            provenance={"source": "export", "human_reviewed": False},
        ),
        PullRecord(
            item_id=long_id,
            connector_id="local_md",
            kind="markdown",
            title="Second note with long id",
            url=None,
            captured_at="2026-12-18T00:00:00+00:00",
            text="Second note body that should not leave a dangling partial heading fragment.",
            raw={"id": long_id},
            provenance={"source": "export", "human_reviewed": False},
        ),
    ]
    ingest_pull_records(records, raw_store=store, source_id="src_md", db_path=db_path)

    # Sweep tight budgets around the boundary where item 2 would truncate mid-ID.
    for budget in range(30, 120, 4):
        packed = query.pack_work(budget_tokens=budget, all_time=True, db_path=str(db_path))
        assert packed["token_estimate"] <= budget
        cited_ids = {cite["item_id"] for cite in packed["cites"]}
        if long_id not in cited_ids:
            assert "## [md_" not in packed["text"]


def test_connect_closes_connection_when_norma_configure_fails(tmp_path, monkeypatch):
    closed = []
    real_connect = sqlite3.connect

    class _TrackingConn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def close(self) -> None:
            closed.append(True)
            self._inner.close()

    monkeypatch.setattr(
        db.sqlite3, "connect", lambda *args, **kwargs: _TrackingConn(real_connect(*args, **kwargs))
    )

    def _boom(_conn, _cfg):
        raise RuntimeError("configure boom")

    monkeypatch.setattr(db, "configure_sqlite_connection", _boom)

    with pytest.raises(RuntimeError, match="configure boom"):
        db.connect(tmp_path / "fail.db")
    assert closed == [True]
