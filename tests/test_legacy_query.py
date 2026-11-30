"""Legacy query reads must preserve files and apply time rules before limits."""

import hashlib
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from connectors.base import PullRecord
from lake import query
from lake.ingest import ingest_pull_records
from lake.raw_store import LocalRawStore


def record():
    return PullRecord(
        item_id="item/1",
        connector_id="notion",
        kind="page",
        title="Recovery",
        url=None,
        captured_at="2026-10-30T00:00:00Z",
        text="Synthetic recovery evidence",
        raw={"v": 1},
    )


def test_mixed_offsets_filter_before_limit_and_order_by_instant(tmp_path, monkeypatch):
    monkeypatch.setattr(query, "_now", lambda: datetime(2026, 10, 31, tzinfo=UTC))
    first = record()
    rows = [
        replace(first, item_id=f"old-{n}", captured_at="2026-10-30T01:00:00+14:00")
        for n in range(8)
    ]
    rows += [
        replace(first, item_id="valid", captured_at="2026-10-29T23:00:00-05:00"),
        replace(first, item_id="latest", captured_at="2026-10-30T10:00:00-05:00"),
    ]
    db = tmp_path / "lake.db"
    ingest_pull_records(rows, db_path=db, raw_store=LocalRawStore(tmp_path / "raw"))
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    assert [
        r["item_id"]
        for r in query.search("recovery", since_days=1, limit=2, db_path=db)["items"]
    ] == ["latest", "valid"]
    assert {
        r["item_id"] for r in query.pack_work(since_days=1, db_path=db)["items"]
    } == {"latest", "valid"}
    assert query.get("valid", db_path=db)["text"]
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    assert {p.name for p in tmp_path.iterdir()} == {"lake.db", "raw"}


@pytest.mark.parametrize(
    "call",
    [
        lambda db: query.search(db_path=db),
        lambda db: query.get("x", db_path=db),
        lambda db: query.pack_work(db_path=db),
    ],
)
def test_missing_database_read_does_not_create_parent(tmp_path, call):
    path = tmp_path / "absent" / "lake.db"
    with pytest.raises(ValueError, match="does not exist"):
        call(path)
    assert not path.parent.exists()


def test_pack_budget_zero_and_negative_are_consistent(tmp_path):
    db = tmp_path / "lake.db"
    ingest_pull_records(
        [record()], db_path=db, raw_store=LocalRawStore(tmp_path / "raw")
    )
    for function in (query.pack, query.pack_work):
        result = function(budget_tokens=0, db_path=db)
        assert result["budget_tokens"] == result["token_estimate"] == 0
        assert result["text"] == "" and not result["items"] and not result["cites"]
        with pytest.raises(ValueError, match="nonnegative"):
            function(budget_tokens=-1, db_path=db)
    with pytest.raises(ValueError, match="since_days"):
        query.search(since_days=-1, db_path=db)


def test_get_legacy_schema_never_migrates(tmp_path):
    db = tmp_path / "lake.db"
    ingest_pull_records(
        [record()], db_path=db, raw_store=LocalRawStore(tmp_path / "raw")
    )
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE item_details")
    before = db.read_bytes()
    assert query.get("item/1", db_path=db)["provenance"]["source"] == "platform"
    assert db.read_bytes() == before
