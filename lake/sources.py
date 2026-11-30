"""Persisted source state; querying it never loads credentials or calls APIs."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from lake.read_db import open_snapshot


def update_source(
    conn: sqlite3.Connection,
    source_id: str,
    connector_id: str,
    config_json: str,
    updated_at: str,
    *,
    cursor: dict | None = None,
) -> None:
    """Update within ingestion's transaction, retaining an omitted cursor."""
    previous = conn.execute(
        "SELECT connector_id FROM sources WHERE source_id=?", (source_id,)
    ).fetchone()
    if previous is not None and previous[0] != connector_id:
        raise ValueError("source ID belongs to a different connector")
    conn.execute(
        "INSERT INTO sources(source_id,connector_id,config_json,status,cursor_json,updated_at) "
        "VALUES(?,?,?,'connected',?,?) ON CONFLICT(source_id) DO UPDATE SET "
        "status='connected', updated_at=excluded.updated_at, "
        "config_json=excluded.config_json, "
        "cursor_json=CASE WHEN ? THEN excluded.cursor_json ELSE sources.cursor_json END",
        (
            source_id,
            connector_id,
            config_json,
            json.dumps(cursor or {}),
            updated_at,
            cursor is not None,
        ),
    )


def source_cursor(db_path: str | Path, source_id: str, connector_id: str) -> dict:
    """Read an opaque stored cursor for explicit resume; never print its contents."""
    if not Path(db_path).is_file():
        return {}
    with closing(open_snapshot(db_path)) as conn:
        row = conn.execute(
            "SELECT connector_id,cursor_json FROM sources WHERE source_id=?",
            (source_id,),
        ).fetchone()
        if row is None:
            return {}
        if row["connector_id"] != connector_id:
            raise ValueError("source ID belongs to a different connector")
        cursor = json.loads(row["cursor_json"] or "{}")
        if not isinstance(cursor, dict):
            raise ValueError("invalid persisted source cursor")  # noqa: TRY004 -- persisted data corruption
        return cursor


def list_sources(db_path: str | Path | None = None) -> dict[str, Any]:
    """Report stored sources and live/deleted counts, excluding config and tokens."""
    with closing(open_snapshot(db_path)) as conn:
        rows = conn.execute(
            "SELECT s.source_id,s.connector_id,s.status,s.updated_at,s.cursor_json, "
            "SUM(CASE WHEN i.tombstone=0 THEN 1 ELSE 0 END) AS live_items, "
            "SUM(CASE WHEN i.tombstone=1 THEN 1 ELSE 0 END) AS deleted_items "
            "FROM sources s LEFT JOIN items i USING(source_id) GROUP BY s.source_id ORDER BY s.source_id"
        ).fetchall()
    return {
        "connectors": [
            {
                "source_id": row["source_id"],
                "connector_id": row["connector_id"],
                "status": row["status"],
                "updated_at": row["updated_at"],
                "has_cursor": row["cursor_json"] not in (None, "", "{}"),
                "live_items": row["live_items"],
                "deleted_items": row["deleted_items"],
            }
            for row in rows
        ],
        "status_scope": "persisted_last_success_not_live_platform_health",
    }
