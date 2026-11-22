"""SQLite connection + schema init for the Evidence lake."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from lake.search_index import normalize_for_fts

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def default_db_path() -> Path:
    override = os.environ.get("EVIDPLANE_DB") or os.environ.get("PUPPIS_DB")
    if override:
        return Path(override).expanduser().resolve()
    return (_REPO_ROOT / "data" / "puppis.db").resolve()


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path else default_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def upsert_search_row(
    conn: sqlite3.Connection,
    item_id: str,
    title: str | None,
    collection: str | None,
    body: str | None,
) -> None:
    """Keep items_search_fts in sync for one active item."""
    conn.execute("DELETE FROM items_search_fts WHERE item_id = ?", (item_id,))
    conn.execute(
        "INSERT INTO items_search_fts(item_id, title, collection, body) VALUES (?, ?, ?, ?)",
        (
            item_id,
            normalize_for_fts(title),
            normalize_for_fts(collection),
            normalize_for_fts(body),
        ),
    )


def delete_search_row(conn: sqlite3.Connection, item_id: str) -> None:
    conn.execute("DELETE FROM items_search_fts WHERE item_id = ?", (item_id,))


def sync_search_index(conn: sqlite3.Connection) -> int:
    """Backfill missing active rows and prune tombstoned/deleted rows in items_search_fts."""
    conn.execute(
        """
        DELETE FROM items_search_fts
        WHERE item_id NOT IN (SELECT item_id FROM items WHERE tombstone = 0)
        """
    )
    missing = conn.execute(
        """
        SELECT item_id, title, collection, body
        FROM items
        WHERE tombstone = 0
          AND item_id NOT IN (SELECT item_id FROM items_search_fts)
        """
    ).fetchall()
    if missing:
        conn.executemany(
            "INSERT INTO items_search_fts(item_id, title, collection, body) VALUES (?, ?, ?, ?)",
            [
                (
                    row["item_id"],
                    normalize_for_fts(row["title"]),
                    normalize_for_fts(row["collection"]),
                    normalize_for_fts(row["body"]),
                )
                for row in missing
            ],
        )
    return len(missing)


def init_db(conn: sqlite3.Connection) -> None:
    """Apply lake/schema.sql + additive migrations + search index sync."""
    sql = _SCHEMA_PATH.read_text(encoding="utf-8")
    conn.executescript(sql)
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(items)")}
    for name, definition in {
        "provenance_json": "TEXT",
        "valid_from": "TEXT",
        "valid_to": "TEXT",
        "content_sha256": "TEXT",
        "raw_uri": "TEXT",
        "collection": "TEXT",
    }.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE items ADD COLUMN {name} {definition}")
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS items_search_fts USING fts5(
          item_id UNINDEXED,
          title,
          collection,
          body,
          tokenize='unicode61'
        )
        """
    )
    sync_search_index(conn)
    conn.commit()


def item_count(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) AS n FROM items WHERE tombstone = 0").fetchone()
    return int(row["n"]) if row else 0
