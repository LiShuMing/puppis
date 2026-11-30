"""Bind indexed evidence and its historical metadata to immutable raw objects."""

from __future__ import annotations

import hashlib
import json
import sqlite3

from lake.models import Evidence


def evidence_digest(evidence: Evidence, source_id: str) -> str:
    """Identify evidence independently of the raw store's absolute location."""
    payload = evidence.model_dump(exclude={"raw_uri"})
    if evidence.collection is None:
        payload.pop("collection", None)  # Keep v1 archive hashes stable.
    payload["source_id"] = source_id
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


def record_version(
    conn: sqlite3.Connection, evidence: Evidence, source_id: str, recorded_at: str
) -> None:
    """Record current binding and history within the caller's transaction."""
    raw = conn.execute(
        "SELECT raw_id FROM raw_objects WHERE source_id=? AND item_id=? AND content_hash=?",
        (source_id, evidence.item_id, evidence.content_sha256),
    ).fetchone()
    if raw is None:
        raise ValueError("evidence has no raw object record")
    raw_id = raw["raw_id"]
    # Relocating identical bytes (e.g. reimporting a legacy object) changes only
    # its storage locator. Evidence identity deliberately excludes that locator.
    conn.execute(
        "UPDATE item_versions SET evidence_json=json_set(evidence_json, '$.raw_uri', ?) "
        "WHERE raw_id=? AND json_extract(evidence_json, '$.raw_uri') IS NOT ?",
        (evidence.raw_uri, raw_id, evidence.raw_uri),
    )
    conn.execute(
        "INSERT INTO item_raw_refs(item_id, raw_id) VALUES (?, ?) "
        "ON CONFLICT(item_id) DO UPDATE SET raw_id=excluded.raw_id",
        (evidence.item_id, raw_id),
    )
    conn.execute(
        "INSERT OR IGNORE INTO item_versions "
        "(item_id, version_sha256, raw_id, evidence_json, recorded_at) VALUES (?, ?, ?, ?, ?)",
        (
            evidence.item_id,
            evidence_digest(evidence, source_id),
            raw_id,
            evidence.model_dump_json(),
            recorded_at,
        ),
    )


def record_tombstone(conn: sqlite3.Connection, item_id: str, recorded_at: str) -> None:
    """Retain the last verified raw binding when a complete source scan removes an item."""
    row = conn.execute(
        """SELECT i.*, r.content_hash, r.uri
           FROM items i JOIN item_raw_refs ref USING(item_id)
           JOIN raw_objects r USING(raw_id) WHERE i.item_id = ?""",
        (item_id,),
    ).fetchone()
    if row is None:
        return  # A legacy row without an exact raw binding remains unverified.
    evidence = Evidence(
        item_id=item_id,
        connector_id=row["connector_id"],
        kind=row["kind"],
        title=row["title"],
        url=row["source_url"],
        captured_at=row["captured_at"],
        valid_from=row["valid_from"],
        valid_to=row["valid_to"],
        content_sha256=row["content_hash"],
        raw_uri=row["uri"],
        text=row["body"],
        deleted=True,
        provenance=json.loads(row["provenance_json"]),
        collection=row["collection"],
    )
    record_version(conn, evidence, row["source_id"], recorded_at)
