"""Bounded read-only current source snapshots and deterministic version identity."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path


def version_digest(body, title, url, captured_at, connector, provenance):
    value = json.dumps(
        [body, title, url, captured_at, connector, provenance], ensure_ascii=False
    )
    return hashlib.sha256(value.encode()).hexdigest()


def snapshots(db_path: Path, item_ids: list[str]) -> dict[str, dict]:
    if len(item_ids) > 72:
        raise ValueError("too many source snapshots")
    path = Path(db_path).resolve()
    if not path.is_file():
        raise ValueError("source database missing")
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
    result, chars = {}, 0
    try:
        conn.row_factory = sqlite3.Row
        deadline = time.monotonic() + 3
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        # A single read transaction keeps all cited versions from the same snapshot.
        conn.execute("BEGIN")
        for key in dict.fromkeys(item_ids):
            size = conn.execute(
                "SELECT length(body) FROM items WHERE item_id=? AND tombstone=0", (key,)
            ).fetchone()
            if size is None:
                continue
            chars += size[0]
            if size[0] > 2_000_000 or chars > 8_000_000:
                raise ValueError("source snapshot character bound exceeded")
            row = conn.execute(
                """SELECT i.*, d.provenance_json AS source_provenance FROM items i
                LEFT JOIN item_details d USING(item_id) WHERE i.item_id=?""",
                (key,),
            ).fetchone()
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
            result[key] = {
                "item_id": key,
                "text": row["body"],
                "title": row["title"],
                "source_url": row["source_url"],
                "captured_at": row["captured_at"],
                "connector_id": row["connector_id"],
                "provenance": provenance,
                "role": provenance.get("author_role", "unknown"),
                "version_sha256": version,
            }
        return result
    finally:
        conn.close()
