"""Portable, verified evidence archives; excludes connector secrets and reviews.

Only new output directories are accepted. A completed directory is published by
rename after the snapshot and every referenced object have passed validation.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from lake import raw_objects
from lake.db import hydrate_legacy_item_metadata, init_db, sync_search_index
from lake.models import Evidence
from lake.raw_store import LocalRawStore, S3RawStore
from lake.versions import evidence_digest

_TABLES = (
    "sources",
    "raw_objects",
    "items",
    "item_details",
    "item_raw_refs",
    "item_versions",
)
_ITEM_MIRRORS = {
    "provenance_json",
    "valid_from",
    "valid_to",
    "content_sha256",
    "raw_uri",
}
_MAX_MANIFEST_BYTES = raw_objects.MAX_OBJECT_BYTES
_MAX_ROWS = 100_000
_MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024


def _new_staging(destination: Path) -> Path:
    if destination.exists() or destination.is_symlink():
        raise ValueError("destination must not exist")
    destination.parent.mkdir(parents=True, exist_ok=True)
    path = Path(tempfile.mkdtemp(prefix=".evidplane-archive-", dir=destination.parent))
    return path


def _insert_rows(conn: sqlite3.Connection, tables: dict[str, list[dict]]) -> None:
    for table in _TABLES:
        columns = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
        if table == "items":
            columns = [name for name in columns if name not in _ITEM_MIRRORS]
        required = set(columns)
        for row in tables[table]:
            if not isinstance(row, dict) or (
                set(row) != required
                and (table != "items" or set(row) != required - {"collection"})
            ):
                raise ValueError(f"invalid archive columns: {table}")
            # Names come only from the installed schema, never from the archive.
            sql = f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})"
            conn.execute(sql, [row.get(name) for name in columns])


def _validate_tables(tables: dict[str, list[dict]]) -> None:
    if not isinstance(tables, dict) or set(tables) != set(_TABLES):
        raise ValueError("invalid archive table set")
    if any(
        not isinstance(rows, list) or len(rows) > _MAX_ROWS for rows in tables.values()
    ):
        raise ValueError("archive row limit exceeded")
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        init_db(conn)
        try:
            _insert_rows(conn, tables)
        except (sqlite3.Error, TypeError) as exc:
            raise ValueError("invalid archive rows or references") from exc
        missing = conn.execute(
            "SELECT 1 FROM items i LEFT JOIN item_raw_refs r USING(item_id) "
            "LEFT JOIN item_details d USING(item_id) WHERE r.raw_id IS NULL "
            "OR d.item_id IS NULL LIMIT 1"
        ).fetchone()
        if missing:
            raise ValueError(
                "legacy evidence lacks current raw binding/details; explicitly reimport first"
            )
        raws = {r["raw_id"]: r for r in tables["raw_objects"]}
        sources = {r["source_id"]: r for r in tables["sources"]}
        versions = {}
        for row in tables["item_versions"]:
            ev = Evidence.model_validate_json(row["evidence_json"])
            raw = raws[row["raw_id"]]
            if (
                row["item_id"] != ev.item_id
                or raw["item_id"] != ev.item_id
                or raw["content_hash"] != ev.content_sha256
                or raw["uri"] != ev.raw_uri
                or evidence_digest(ev, raw["source_id"]) != row["version_sha256"]
                or sources[raw["source_id"]]["connector_id"] != ev.connector_id
            ):
                raise ValueError("invalid historical evidence binding")
            versions[(ev.item_id, row["version_sha256"])] = row["raw_id"]
        for row in conn.execute(
            "SELECT i.*, d.provenance_json AS stored_provenance, d.valid_from AS stored_from, "
            "d.valid_to AS stored_to, r.raw_id "
            "FROM items i JOIN item_details d USING(item_id) JOIN item_raw_refs r USING(item_id)"
        ):
            raw = raws[row["raw_id"]]
            ev = Evidence(
                item_id=row["item_id"],
                connector_id=row["connector_id"],
                kind=row["kind"],
                title=row["title"],
                url=row["source_url"],
                text=row["body"],
                captured_at=row["captured_at"],
                valid_from=row["stored_from"],
                valid_to=row["stored_to"],
                provenance=json.loads(row["stored_provenance"]),
                collection=row["collection"],
                raw_uri=raw["uri"],
                content_sha256=raw["content_hash"],
                deleted=bool(row["tombstone"]),
            )
            if (
                row["source_id"] != raw["source_id"]
                or versions.get((ev.item_id, evidence_digest(ev, row["source_id"])))
                != row["raw_id"]
            ):
                raise ValueError("current evidence has no matching historical version")


def export_archive(
    db_path: str | Path, raw_store: LocalRawStore | S3RawStore, destination: str | Path
) -> dict[str, Any]:
    """Export one read-only SQLite snapshot and all its verified raw versions.

    Raises:
        ValueError: Destination exists, references are incomplete, or bytes differ.
        OSError: An object cannot be read or the archive cannot be published.
    """
    destination = Path(destination).absolute()
    stage = _new_staging(destination)
    try:
        uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            tables = {
                table: [
                    dict(r)
                    for r in conn.execute(
                        f"SELECT * FROM {table} LIMIT {_MAX_ROWS + 1}"
                    )
                ]
                for table in _TABLES
            }
        for item in tables["items"]:
            for key in _ITEM_MIRRORS:
                item.pop(key, None)
        for source in tables["sources"]:
            source["config_json"] = "{}"
        _validate_tables(tables)
        total_bytes = 0
        seen = set()
        for row in tables["raw_objects"]:
            digest = row["content_hash"]
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError("invalid object digest")
            # Validate every URI even when multiple records share a digest.
            data = raw_store.read(row["uri"], digest)
            if digest not in seen:
                total_bytes += len(data)
                if total_bytes > _MAX_TOTAL_BYTES:
                    raise ValueError("archive total object size limit exceeded")
                raw_objects.publish_immutable(stage / "objects" / f"{digest}.raw", data)
                seen.add(digest)
        manifest = {"format": "evidplane-evidence-v1", "tables": tables}
        encoded = json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode()
        if len(encoded) > _MAX_MANIFEST_BYTES:
            raise ValueError("archive manifest size limit exceeded")
        raw_objects.publish_immutable(stage / "manifest.json", encoded)
        if destination.exists():
            raise ValueError("destination appeared during export")
        stage.rename(destination)
        return {
            "archive": str(destination),
            "items": len(tables["items"]),
            "objects": len(seen),
            "object_bytes": total_bytes,
        }
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def _read_manifest(archive: Path) -> dict[str, list[dict]]:
    with (archive / "manifest.json").open("rb") as handle:
        data = handle.read(_MAX_MANIFEST_BYTES + 1)
    if len(data) > _MAX_MANIFEST_BYTES:
        raise ValueError("archive manifest size limit exceeded")
    manifest = json.loads(data)
    if (
        not isinstance(manifest, dict)
        or manifest.get("format") != "evidplane-evidence-v1"
    ):
        raise ValueError("unsupported archive format")
    tables = manifest.get("tables")
    _validate_tables(tables)
    return tables


def restore_archive(archive: str | Path, destination: str | Path) -> dict[str, Any]:
    """Verify a portable archive, restore into a new directory, and rebuild FTS.

    A failed restore removes only its own unpublished staging directory. Reviews
    and credentials are deliberately excluded from this evidence-only format.
    """
    archive = Path(archive).resolve()
    destination = Path(destination).absolute()
    tables = _read_manifest(archive)
    total_bytes = 0
    seen = set()
    for raw in tables["raw_objects"]:
        digest = raw["content_hash"]
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("invalid object digest")
        if digest not in seen:
            path = archive / "objects" / f"{digest}.raw"
            if path.is_symlink() or not path.resolve().is_relative_to(archive):
                raise ValueError("archive object escapes archive directory")
            total_bytes += len(raw_objects.read_verified(path, digest))
            if total_bytes > _MAX_TOTAL_BYTES:
                raise ValueError("archive total object size limit exceeded")
            seen.add(digest)
    stage = _new_staging(destination)
    try:
        store = LocalRawStore(stage / "raw")
        sources = {r["source_id"]: r for r in tables["sources"]}
        new_uris = {}
        for raw in tables["raw_objects"]:
            digest = raw["content_hash"]
            data = raw_objects.read_verified(
                archive / "objects" / f"{digest}.raw", digest
            )
            when = datetime.fromisoformat(raw["fetched_at"])
            connector = sources[raw["source_id"]]["connector_id"]
            _, staged_uri = store.write(connector, raw["item_id"], data, when=when)
            relative = Path(unquote(urlsplit(staged_uri).path)).relative_to(stage)
            raw["uri"] = (destination / relative).as_uri()
            new_uris[raw["raw_id"]] = raw["uri"]
        for row in tables["item_versions"]:
            ev = json.loads(row["evidence_json"])
            ev["raw_uri"] = new_uris[row["raw_id"]]
            row["evidence_json"] = json.dumps(ev, ensure_ascii=False)
        for source in tables["sources"]:
            source["config_json"] = "{}"
            source["status"] = "restored"
        _validate_tables(tables)
        with closing(sqlite3.connect(stage / "lake.db")) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            init_db(conn)
            _insert_rows(conn, tables)
            hydrate_legacy_item_metadata(conn)
            sync_search_index(conn)
            conn.execute("INSERT INTO items_fts(items_fts) VALUES('rebuild')")
            conn.commit()
        if destination.exists():
            raise ValueError("destination appeared during restore")
        stage.rename(destination)
        return {
            "directory": str(destination),
            "db": str(destination / "lake.db"),
            "raw_root": str(destination / "raw"),
            "items": len(tables["items"]),
        }
    finally:
        if stage.exists():
            shutil.rmtree(stage)
