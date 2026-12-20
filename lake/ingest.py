"""Upsert PullRecord / Evidence into the lake (raw already written or written here)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse
from uuid import uuid4

from connectors.base import PullRecord
from lake import chinese_index, chunk_index
from lake.db import (
    connect,
    default_db_path,
    delete_search_row,
    init_db,
    upsert_search_row,
)
from lake.models import Evidence
from lake.raw_store import RawStore, _serialize_payload, open_raw_store
from lake.sources import update_source
from lake.versions import record_tombstone, record_version

_SH_TZ = timezone(timedelta(hours=8))
_DEFAULT_SOURCE_PREFIX = "src"


class IngestError(RuntimeError):
    """Raised when raw write or upsert fails after recording to errors/ when possible."""

    def __init__(self, message: str, *, error_uri: str | None = None) -> None:
        super().__init__(message)
        self.error_uri = error_uri


def _now() -> datetime:
    return datetime.now(_SH_TZ)


def _parse_captured(value: str) -> datetime:
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _safe_err_name(item_id: str) -> str:
    return hashlib.sha256(item_id.encode("utf-8")).hexdigest()


def _resolve_collection(ev: Evidence) -> str | None:
    if ev.collection:
        return ev.collection
    prov_col = ev.provenance.get("collection")
    if isinstance(prov_col, str) and prov_col.strip():
        return prov_col.strip()
    return None


def _local_raw_exists(uri: str | None) -> bool:
    if not uri:
        return False
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return True
    return Path(unquote(parsed.path)).is_file()


def upsert_evidence(
    items: Iterable[Evidence],
    *,
    source_id: str | None = None,
    db_path: str | Path | None = None,
    config_json: str = "{}",
    connector_id: str | None = None,
    cursor: dict | None = None,
) -> dict[str, Any]:
    """Insert or replace Evidence rows + raw_objects metadata.

    Idempotent on item_id: identical re-ingest updates the same row (no duplicate
    items). raw_objects rows are unique on (source_id, item_id, content_hash).
    """
    path = Path(db_path) if db_path else default_db_path()
    conn = connect(path)
    now_s = _now().isoformat()
    upserted = 0
    inserted = 0
    updated = 0
    unchanged = 0
    by_connector: dict[str, int] = {}
    try:
        init_db(conn)
        if cursor is not None and (source_id is None or connector_id is None):
            raise ValueError("cursor commit requires explicit source and connector IDs")
        conn.execute("BEGIN IMMEDIATE")
        has_chinese_index = chinese_index.index_available(conn)
        has_chunk_index = chunk_index.index_available(conn)
        for ev in items:
            prev = conn.execute(
                """
                SELECT body, source_url, title, source_id, connector_id, tombstone, collection, content_sha256
                FROM items WHERE item_id = ?
                """,
                (ev.item_id,),
            ).fetchone()
            sid = source_id or f"{_DEFAULT_SOURCE_PREFIX}_{ev.connector_id}"
            if connector_id is not None and connector_id != ev.connector_id:
                raise ValueError("batch connector does not match record")
            if prev is not None:
                if source_id is None and connector_id is None:
                    # Legacy implicit writes can replace records; same-connector
                    # updates retain their established source.
                    if prev["connector_id"] == ev.connector_id:
                        sid = prev["source_id"]
                elif (
                    prev["source_id"] != sid or prev["connector_id"] != ev.connector_id
                ):
                    raise ValueError("item_id already belongs to a different source")
            update_source(conn, sid, ev.connector_id, config_json, now_s)
            raw_id = (
                "raw_"
                + hashlib.sha256(
                    f"{sid}\0{ev.item_id}\0{ev.content_sha256}".encode()
                ).hexdigest()
            )
            conn.execute(
                """
                INSERT INTO raw_objects
                  (raw_id, source_id, item_id, content_hash, uri, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_id, item_id, content_hash) DO UPDATE SET uri=excluded.uri
                """,
                (
                    raw_id,
                    sid,
                    ev.item_id,
                    ev.content_sha256,
                    ev.raw_uri or "",
                    ev.captured_at,
                ),
            )
            prov = ev.provenance.get("source", "platform")
            if not isinstance(prov, str):
                prov = "platform"
            collection = _resolve_collection(ev)
            if ev.collection != collection:
                ev = ev.model_copy(update={"collection": collection})
            prov_json = json.dumps(ev.provenance, ensure_ascii=False)
            conn.execute(
                """
                INSERT INTO items
                  (item_id, source_id, connector_id, kind, title, body, source_url,
                   captured_at, ingested_at, trust_level, provenance, tombstone,
                   provenance_json, valid_from, valid_to, content_sha256, raw_uri, collection)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(item_id) DO UPDATE SET
                  source_id=excluded.source_id,
                  connector_id=excluded.connector_id,
                  kind=excluded.kind,
                  title=excluded.title,
                  body=excluded.body,
                  source_url=excluded.source_url,
                  captured_at=excluded.captured_at,
                  ingested_at=excluded.ingested_at,
                  provenance=excluded.provenance,
                  trust_level=excluded.trust_level,
                  provenance_json=excluded.provenance_json,
                  valid_from=excluded.valid_from,
                  valid_to=excluded.valid_to,
                  content_sha256=excluded.content_sha256,
                  raw_uri=excluded.raw_uri,
                  collection=excluded.collection,
                  tombstone=excluded.tombstone
                """,
                (
                    ev.item_id,
                    sid,
                    ev.connector_id,
                    ev.kind,
                    ev.title,
                    ev.text or "",
                    ev.url,
                    ev.captured_at,
                    now_s,
                    0.5
                    if prov == "agent"
                    and ev.provenance.get("human_reviewed") is not True
                    else 1.0,
                    prov,
                    int(ev.deleted),
                    prov_json,
                    ev.valid_from,
                    ev.valid_to,
                    ev.content_sha256,
                    ev.raw_uri,
                    collection,
                ),
            )
            if ev.deleted:
                delete_search_row(conn, ev.item_id)
            else:
                upsert_search_row(conn, ev.item_id, ev.title, collection, ev.text or "")
            conn.execute(
                """INSERT INTO item_details(item_id, provenance_json, valid_from, valid_to)
                   VALUES (?, ?, ?, ?) ON CONFLICT(item_id) DO UPDATE SET
                   provenance_json=excluded.provenance_json, valid_from=excluded.valid_from,
                   valid_to=excluded.valid_to""",
                (ev.item_id, prov_json, ev.valid_from, ev.valid_to),
            )
            record_version(conn, ev, sid, now_s)
            if has_chunk_index:
                chunk_index.sync_item(conn, ev.item_id)
            if has_chinese_index:
                rowid = conn.execute(
                    "SELECT rowid FROM items WHERE item_id=?", (ev.item_id,)
                ).fetchone()[0]
                title, body = (
                    ("", "") if ev.deleted else (ev.title or "", ev.text or "")
                )
                chinese_index.sync_item(conn, rowid, title, body)
            upserted += 1
            by_connector[ev.connector_id] = by_connector.get(ev.connector_id, 0) + 1
            if prev is None:
                inserted += 1
            elif (
                prev["tombstone"] == int(ev.deleted)
                and (prev["body"] or "") == (ev.text or "")
                and (prev["source_url"] or None) == (ev.url or None)
                and (prev["title"] or None) == (ev.title or None)
                and (prev["collection"] or None) == collection
                and (prev["content_sha256"] or None) == ev.content_sha256
            ):
                unchanged += 1
            else:
                updated += 1
        if connector_id is not None:
            sid = source_id or f"{_DEFAULT_SOURCE_PREFIX}_{connector_id}"
            update_source(conn, sid, connector_id, config_json, now_s, cursor=cursor)
        conn.commit()
        return {
            "db": str(path),
            "upserted": upserted,
            "inserted": inserted,
            "updated": updated,
            "unchanged": unchanged,
            "by_connector": by_connector,
        }
    finally:
        conn.close()


def reconcile_source_tombstones(
    source_id: str,
    active_item_ids: set[str],
    *,
    db_path: str | Path | None = None,
) -> int:
    """Tombstone active items of source_id missing from a complete scan.

    Historical raw_objects are preserved; only items.tombstone and search index
    are updated.
    """
    path = Path(db_path) if db_path else default_db_path()
    conn = connect(path)
    now_s = _now().isoformat()
    try:
        init_db(conn)
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT item_id FROM items WHERE source_id = ? AND tombstone = 0",
            (source_id,),
        ).fetchall()
        to_remove = [
            row["item_id"] for row in rows if row["item_id"] not in active_item_ids
        ]
        for item_id in to_remove:
            conn.execute(
                "UPDATE items SET tombstone = 1, ingested_at = ? WHERE item_id = ?",
                (now_s, item_id),
            )
            delete_search_row(conn, item_id)
            record_tombstone(conn, item_id, now_s)
        if to_remove:
            conn.execute(
                "UPDATE sources SET updated_at = ? WHERE source_id = ?",
                (now_s, source_id),
            )
        conn.commit()
        return len(to_remove)
    finally:
        conn.close()


def ingest_pull_records(
    records: Iterable[PullRecord],
    *,
    raw_store: RawStore | None = None,
    source_id: str | None = None,
    db_path: str | Path | None = None,
    config: dict[str, Any] | None = None,
    skip_unchanged: bool = False,
    connector_id: str | None = None,
    cursor: dict | None = None,
) -> dict[str, Any]:
    """Write raw objects then upsert Evidence derived from PullRecords.

    Raw write failures are recorded under sources/<connector>/errors/ then raised
    as IngestError (never silent drop). When ``skip_unchanged=True``, active
    items whose serialized payload SHA-256 and metadata match the DB are skipped
    without rewriting raw objects.
    """
    store = raw_store or open_raw_store()
    path = Path(db_path) if db_path else default_db_path()
    existing_by_id: dict[str, dict[str, Any]] = {}
    if skip_unchanged:
        conn = connect(path)
        try:
            init_db(conn)
            if source_id:
                rows = conn.execute(
                    """
                    SELECT item_id, source_id, title, body, source_url, collection,
                           content_sha256, raw_uri, provenance_json, captured_at, tombstone
                    FROM items WHERE source_id = ? AND tombstone = 0
                    """,
                    (source_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT item_id, source_id, title, body, source_url, collection,
                           content_sha256, raw_uri, provenance_json, captured_at, tombstone
                    FROM items WHERE tombstone = 0
                    """
                ).fetchall()
            existing_by_id = {row["item_id"]: dict(row) for row in rows}
        finally:
            conn.close()

    evidence: list[Evidence] = []
    raw_uris: list[str] = []
    skipped_unchanged = 0
    skipped_by_connector: dict[str, int] = {}
    for rec in records:
        sid = source_id or f"{_DEFAULT_SOURCE_PREFIX}_{rec.connector_id}"
        collection = rec.collection or (
            rec.provenance.get("collection")
            if isinstance(rec.provenance.get("collection"), str)
            else None
        )
        if connector_id is not None and connector_id != rec.connector_id:
            raise ValueError("batch connector does not match record")
        if skip_unchanged and not rec.deleted and rec.item_id in existing_by_id:
            prev = existing_by_id[rec.item_id]
            sha_candidate = hashlib.sha256(_serialize_payload(rec.raw)).hexdigest()
            prov_json = json.dumps(rec.provenance, ensure_ascii=False)
            if (
                prev["source_id"] == sid
                and prev["tombstone"] == 0
                and prev["content_sha256"] == sha_candidate
                and (prev["title"] or None) == (rec.title or None)
                and (prev["body"] or "") == (rec.text or "")
                and (prev["source_url"] or None) == (rec.url or None)
                and (prev["collection"] or None) == collection
                and (prev["provenance_json"] or "") == prov_json
                and (prev["captured_at"] or "") == rec.captured_at
                and _local_raw_exists(prev["raw_uri"])
            ):
                skipped_unchanged += 1
                skipped_by_connector[rec.connector_id] = (
                    skipped_by_connector.get(rec.connector_id, 0) + 1
                )
                if prev["raw_uri"]:
                    raw_uris.append(prev["raw_uri"])
                continue

        when = None
        try:
            when = _parse_captured(rec.captured_at)
            sha, uri = store.write(rec.connector_id, rec.item_id, rec.raw, when=when)
        except Exception as exc:
            err_payload = {
                "stage": "raw_write",
                "error": type(exc).__name__,
                "item_id": rec.item_id,
                "connector_id": rec.connector_id,
                "captured_at": rec.captured_at,
            }
            err_uri: str | None = None
            try:
                err_uri = store.write_error(
                    rec.connector_id,
                    f"write_{_safe_err_name(rec.item_id)}-{uuid4().hex}",
                    err_payload,
                    when=when,
                )
            except Exception:  # noqa: BLE001 — secondary error logging must not mask raw write failure
                err_uri = None
            raise IngestError(
                f"raw write failed for {rec.item_id}: {type(exc).__name__}",
                error_uri=err_uri,
            ) from exc
        raw_uris.append(uri)
        evidence.append(
            Evidence(
                item_id=rec.item_id,
                connector_id=rec.connector_id,
                kind=rec.kind,
                title=rec.title,
                url=rec.url,
                captured_at=rec.captured_at,
                valid_from=rec.valid_from,
                valid_to=rec.valid_to,
                content_sha256=sha,
                raw_uri=uri,
                text=rec.text,
                provenance=rec.provenance,
                collection=collection,
                deleted=rec.deleted,
            )
        )
    cfg = json.dumps(config or {"mode": "pull"}, ensure_ascii=False)
    try:
        result = upsert_evidence(
            evidence,
            source_id=source_id,
            db_path=path,
            config_json=cfg,
            connector_id=connector_id,
            cursor=cursor,
        )
    except (sqlite3.Error, OSError, ValueError) as exc:
        error_uri = None
        try:
            error_uri = store.write_error(
                evidence[0].connector_id if evidence else "ingest",
                f"database_write-{uuid4().hex}",
                {
                    "stage": "database_write",
                    "error": type(exc).__name__,
                    "source_id": source_id,
                    "objects": [
                        {
                            "item_id": ev.item_id,
                            "raw_uri": ev.raw_uri,
                            "sha256": ev.content_sha256,
                        }
                        for ev in evidence
                    ],
                },
            )
        except Exception:  # noqa: BLE001
            # Diagnostics are best effort and must not hide the database failure.
            error_uri = None
        raise IngestError(
            f"database write failed: {type(exc).__name__}", error_uri=error_uri
        ) from exc
    if skipped_unchanged:
        result["unchanged"] += skipped_unchanged
        result["upserted"] += skipped_unchanged
        for cid, count in skipped_by_connector.items():
            result["by_connector"][cid] = result["by_connector"].get(cid, 0) + count
    result["raw_root"] = str(store.root)
    result["raw_uris"] = raw_uris
    return result
