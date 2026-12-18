"""Regression tests for puppis integration with norma storage and retrieval primitives."""

from __future__ import annotations

import sqlite3

import pytest
from norma.retrieval import normalize_cjk_for_fts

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
