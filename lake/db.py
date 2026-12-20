"""SQLite connection + schema init for the Evidence lake."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from norma.storage import SQLiteBackend, SQLiteConfig, configure_sqlite_connection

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
    try:
        return configure_sqlite_connection(
            conn,
            SQLiteConfig(path=path, wal_mode=False),
        )
    except Exception:
        conn.close()
        raise


def open_backend(
    db_path: Path | str | None = None,
    *,
    read_only: bool = False,
    wal_mode: bool = True,
) -> SQLiteBackend:
    """Open a thread-safe :class:`norma.storage.SQLiteBackend` for the Evidence lake."""
    path = Path(db_path) if db_path else default_db_path()
    return SQLiteBackend(SQLiteConfig(path=path, read_only=read_only, wal_mode=wal_mode))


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


def hydrate_legacy_item_metadata(conn: sqlite3.Connection) -> None:
    """Project legacy side-table metadata into the current console columns."""
    # Carry metadata from databases that used the older side-table layout.
    conn.execute(
        """UPDATE items AS i SET
             provenance_json = COALESCE(i.provenance_json, d.provenance_json),
             valid_from = COALESCE(i.valid_from, d.valid_from),
             valid_to = COALESCE(i.valid_to, d.valid_to)
           FROM item_details AS d WHERE i.item_id = d.item_id AND i.provenance_json IS NULL"""
    )
    conn.execute(
        """UPDATE items AS i SET content_sha256 = r.content_hash, raw_uri = r.uri
           FROM item_raw_refs AS ref JOIN raw_objects AS r USING(raw_id)
           WHERE i.item_id = ref.item_id AND i.content_sha256 IS NULL"""
    )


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
    if "provenance_json" not in columns or "content_sha256" not in columns:
        hydrate_legacy_item_metadata(conn)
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
