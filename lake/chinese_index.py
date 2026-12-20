"""Explicit, rebuildable Chinese bigram FTS5 index in the source database.

Queries never call rebuild. SQL triggers invalidate text changes made by any
writer; normal ingestion repopulates that row in its source transaction. Missing
rows are visible to the reader so it can scan just those rows without hiding a
stale or incomplete index. Source metadata always comes from current items.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from lake.query_analysis import chinese_bigrams

INDEX = "items_cjk_v1"
_FORMAT = "han-bigram-unique-title300-body200000-v1"


def index_available(conn: sqlite3.Connection) -> bool:
    """Inspect optional schema without creating tables or writing metadata."""
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE name IN ('items_cjk_v1','cjk_index_meta')"
        )
    }
    if tables != {INDEX, "cjk_index_meta"}:
        return False
    triggers = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND "
            "name IN ('cjk_invalidate_insert','cjk_invalidate_update','cjk_invalidate_delete')"
        )
    }
    if len(triggers) != 3:
        return False
    return (
        conn.execute(
            "SELECT 1 FROM cjk_index_meta WHERE format=?", (_FORMAT,)
        ).fetchone()
        is not None
    )


def sync_item(conn: sqlite3.Connection, rowid: int, title: str, body: str) -> None:
    """Replace one derived document inside the caller's write transaction."""
    conn.execute("DELETE FROM items_cjk_v1 WHERE rowid=?", (rowid,))
    conn.execute(
        "INSERT INTO items_cjk_v1(rowid,title,body) VALUES (?,?,?)",
        (
            rowid,
            " ".join(chinese_bigrams(title[:300])),
            " ".join(chinese_bigrams(body[:200000])),
        ),
    )


def rebuild(db_path: str | Path, *, timeout_seconds: float = 120) -> dict:
    """Atomically rebuild an existing database's derived index, or roll back.

    Requires explicit write authorization for the selected database. No source
    row, raw object or existing FTS index is changed. The deadline includes SQL
    and Python tokenization; lock waiting is independently capped at two seconds.
    """
    if not 0 < timeout_seconds <= 3600:
        raise ValueError("timeout_seconds must be in (0, 3600]")
    path = Path(db_path).resolve()
    started = time.monotonic()
    before = path.stat().st_size
    deadline = started + timeout_seconds
    conn = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)
    try:
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DROP TABLE IF EXISTS items_cjk_v1")
        conn.execute("CREATE VIRTUAL TABLE items_cjk_v1 USING fts5(title,body)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS cjk_index_meta(format TEXT PRIMARY KEY)"
        )
        conn.execute("DELETE FROM cjk_index_meta")
        conn.execute("INSERT INTO cjk_index_meta VALUES (?)", (_FORMAT,))
        # REPLACE does not always fire DELETE triggers. Invalidate on INSERT
        # as well, so reuse of a rowid cannot expose a previous document's grams.
        conn.execute("""CREATE TRIGGER IF NOT EXISTS cjk_invalidate_insert
            AFTER INSERT ON items BEGIN
              DELETE FROM items_cjk_v1 WHERE rowid=new.rowid;
            END""")
        conn.execute("""CREATE TRIGGER IF NOT EXISTS cjk_invalidate_update
            AFTER UPDATE OF title,body ON items BEGIN
              DELETE FROM items_cjk_v1 WHERE rowid=old.rowid;
            END""")
        conn.execute("""CREATE TRIGGER IF NOT EXISTS cjk_invalidate_delete
            AFTER DELETE ON items BEGIN
              DELETE FROM items_cjk_v1 WHERE rowid=old.rowid;
            END""")
        count = 0
        for rowid, title, body in conn.execute(
            "SELECT rowid,coalesce(title,''),body FROM items ORDER BY rowid"
        ):
            if time.monotonic() > deadline:
                raise TimeoutError("Chinese index rebuild deadline reached")
            sync_item(conn, rowid, title, body)
            count += 1
        conn.commit()
    finally:
        # A deadline must not interrupt rollback/close.
        conn.set_progress_handler(None, 0)
        conn.close()
    return {
        "format": _FORMAT,
        "documents": count,
        "elapsed_ms": (time.monotonic() - started) * 1000,
        "database_bytes_before": before,
        "database_bytes_after": path.stat().st_size,
        "size_note": "whole database, including derived index; not index-only bytes",
    }
