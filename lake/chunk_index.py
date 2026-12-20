"""Explicit, version-bound message chunks and a rebuildable lexical index."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from lake.evidence import version_digest
from lake.query_analysis import chinese_bigrams

_FORMAT = "unicode-window-source-version-v1"
_TABLE = "evidence_chunks_v1"
_TRIGGER_NAMES = (
    "chunks_items_insert",
    "chunks_items_update",
    "chunks_items_delete",
    "chunks_details_insert",
    "chunks_details_update",
    "chunks_details_delete",
    "chunks_fts_insert",
    "chunks_fts_update",
    "chunks_fts_delete",
)


@dataclass(frozen=True)
class ChunkConfig:
    """Offsets and sizes use Python Unicode characters, preserving literal text."""

    size: int = 800
    overlap: int = 120

    def __post_init__(self) -> None:
        if type(self.size) is not int or not 100 <= self.size <= 2000:
            raise ValueError("chunk size must be 100..2000 characters")
        if type(self.overlap) is not int or not 0 <= self.overlap < self.size:
            raise ValueError("chunk overlap must be 0..size-1")


def windows(text: str, config: ChunkConfig) -> list[tuple[int, int]]:
    """Return complete overlapping spans, including a short/empty message once."""
    if len(text) > 2_000_000:
        raise ValueError("message exceeds chunking character limit")
    spans, start = [], 0
    while True:
        end = min(len(text), start + config.size)
        spans.append((start, end))
        if end == len(text):
            return spans
        start = end - config.overlap
        if len(spans) > 10000:
            raise ValueError("message exceeds chunk count limit")


def index_available(conn: sqlite3.Connection) -> bool:
    """Check metadata and invalidation triggers without mutating schema."""
    names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
    if not {_TABLE, "chunks_fts_v1", "chunk_index_meta", *_TRIGGER_NAMES} <= names:
        return False
    return (
        conn.execute(
            "SELECT 1 FROM chunk_index_meta WHERE format=?", (_FORMAT,)
        ).fetchone()
        is not None
    )


def sync_item(conn: sqlite3.Connection, item_id: str) -> int:
    """Replace one message's chunks inside the caller's ingestion transaction."""
    config_row = conn.execute(
        "SELECT size,overlap FROM chunk_index_meta WHERE format=?", (_FORMAT,)
    ).fetchone()
    if config_row is None:
        raise ValueError("unsupported chunk index format")
    config = ChunkConfig(*config_row)
    conn.execute(f"DELETE FROM {_TABLE} WHERE item_id=?", (item_id,))
    row = conn.execute(
        "SELECT i.rowid AS parent_rowid,i.*,d.provenance_json AS source_provenance FROM items i "
        "LEFT JOIN item_details d USING(item_id) WHERE i.item_id=? AND i.tombstone=0",
        (item_id,),
    ).fetchone()
    if row is None:
        return 0
    provenance = (
        json.loads(row["source_provenance"])
        if row["source_provenance"]
        else {"source": row["provenance"]}
    )
    version = version_digest(
        row["body"],
        row["title"],
        row["source_url"],
        row["captured_at"],
        row["connector_id"],
        provenance,
    )
    spans = windows(row["body"], config)
    for start, end in spans:
        identity = json.dumps([item_id, version, start, end])
        key = hashlib.sha256(identity.encode()).hexdigest()
        text = row["body"][start:end]
        grams = " ".join(chinese_bigrams((row["title"] or "")[:300] + "\n" + text))
        conn.execute(
            f"INSERT INTO {_TABLE}(chunk_id,item_id,parent_rowid,version_sha256,start,end,title,text,grams) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                key,
                item_id,
                row["parent_rowid"],
                version,
                start,
                end,
                (row["title"] or "")[:300],
                text,
                grams,
            ),
        )
    return len(spans)


def _schema(conn: sqlite3.Connection, config: ChunkConfig) -> None:
    for name in _TRIGGER_NAMES:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    conn.execute("DROP TABLE IF EXISTS chunks_fts_v1")
    conn.execute(f"DROP TABLE IF EXISTS {_TABLE}")
    conn.execute(f"""CREATE TABLE {_TABLE}(
        chunk_id TEXT UNIQUE NOT NULL, item_id TEXT NOT NULL,
        parent_rowid INTEGER NOT NULL, version_sha256 TEXT NOT NULL,
        start INTEGER NOT NULL, end INTEGER NOT NULL,
        title TEXT NOT NULL, text TEXT NOT NULL, grams TEXT NOT NULL)""")
    conn.execute(f"CREATE INDEX chunk_parent_v1 ON {_TABLE}(item_id)")
    conn.execute(
        f"CREATE VIRTUAL TABLE chunks_fts_v1 USING fts5(title,text,grams,content='{_TABLE}',content_rowid='rowid')"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS chunk_index_meta(format TEXT PRIMARY KEY,size INTEGER,overlap INTEGER)"
    )
    conn.execute("DELETE FROM chunk_index_meta")
    conn.execute(
        "INSERT INTO chunk_index_meta VALUES(?,?,?)",
        (_FORMAT, config.size, config.overlap),
    )
    for event, alias in (("insert", "new"), ("update", "old"), ("delete", "old")):
        conn.execute(f"""CREATE TRIGGER chunks_items_{event} AFTER {event.upper()} ON items BEGIN
            DELETE FROM {_TABLE} WHERE item_id={alias}.item_id OR parent_rowid={alias}.rowid; END""")
        conn.execute(f"""CREATE TRIGGER chunks_details_{event} AFTER {event.upper()} ON item_details BEGIN
            DELETE FROM {_TABLE} WHERE item_id={alias}.item_id; END""")
    conn.execute(f"""CREATE TRIGGER chunks_fts_insert AFTER INSERT ON {_TABLE} BEGIN
        INSERT INTO chunks_fts_v1(rowid,title,text,grams) VALUES(new.rowid,new.title,new.text,new.grams); END""")
    conn.execute(f"""CREATE TRIGGER chunks_fts_delete AFTER DELETE ON {_TABLE} BEGIN
        INSERT INTO chunks_fts_v1(chunks_fts_v1,rowid,title,text,grams) VALUES('delete',old.rowid,old.title,old.text,old.grams); END""")
    conn.execute(f"""CREATE TRIGGER chunks_fts_update AFTER UPDATE ON {_TABLE} BEGIN
        INSERT INTO chunks_fts_v1(chunks_fts_v1,rowid,title,text,grams) VALUES('delete',old.rowid,old.title,old.text,old.grams);
        INSERT INTO chunks_fts_v1(rowid,title,text,grams) VALUES(new.rowid,new.title,new.text,new.grams); END""")


def rebuild(
    db_path: str | Path,
    *,
    config: ChunkConfig | None = None,
    timeout_seconds: float = 120,
) -> dict:
    """Rebuild only derived data in one transaction; failures preserve the old index."""
    if not 0 < timeout_seconds <= 3600:
        raise ValueError("chunk rebuild timeout must be in (0,3600]")
    config = config or ChunkConfig()
    path = Path(db_path).resolve()
    deadline = time.monotonic() + timeout_seconds
    conn = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)
    count = 0
    try:
        conn.row_factory = sqlite3.Row
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        conn.execute("BEGIN IMMEDIATE")
        _schema(conn, config)
        for row in conn.execute(
            "SELECT item_id FROM items WHERE tombstone=0 ORDER BY item_id"
        ):
            if time.monotonic() > deadline:
                raise TimeoutError("chunk rebuild deadline reached")
            count += sync_item(conn, row[0])
            if count > 200_000:
                raise ValueError("chunk index exceeds 200000 chunks")
        conn.commit()
    finally:
        conn.set_progress_handler(None, 0)
        conn.close()
    return {
        "format": _FORMAT,
        "chunks": count,
        "size": config.size,
        "overlap": config.overlap,
    }
