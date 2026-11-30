#!/usr/bin/env python3
"""Import a local export into its own Lake; no cloud requests or fixture seeding."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from connectors.chatgpt import ChatGPTExportConnector
from lake.ingest import ingest_pull_records
from lake.versioned_raw_store import VersionedLocalRawStore


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument(
        "--output", type=Path, required=True, help="Private dedicated output directory"
    )
    args = parser.parse_args()
    os.umask(0o077)
    root = args.output.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    archive_path = args.archive.expanduser().resolve()
    with archive_path.open("rb") as handle:
        archive_hash = hashlib.file_digest(handle, "sha256").hexdigest()
    status_path = root / "import.json"
    if status_path.exists():
        previous = json.loads(status_path.read_text())
        if previous.get("archive_sha256") != archive_hash:
            raise ValueError(
                "output belongs to a different export; choose a new directory"
            )
    connector = ChatGPTExportConnector(archive_path, archive_sha256=archive_hash)
    store = VersionedLocalRawStore(root / "raw")
    totals = Counter()

    def ingest_batch(batch):
        if not batch:
            return
        result = ingest_pull_records(
            batch,
            raw_store=store,
            db_path=root / "lake.db",
            source_id=f"chatgpt_{archive_hash[:16]}",
            config={"mode": "local_export", "archive_sha256": archive_hash},
        )
        for key in ("upserted", "inserted", "updated", "unchanged"):
            totals[key] += result[key]

    status = {
        "archive": str(archive_path),
        "archive_sha256": archive_hash,
        "status": "running",
    }
    status_path.write_text(json.dumps(status, indent=2) + "\n")
    try:
        batch = []
        for record in connector.iter_records():
            batch.append(record)
            if len(batch) == 250:
                ingest_batch(batch)
                batch.clear()
        ingest_batch(batch)
        status.update(
            status="complete",
            counts=dict(totals),
            connector_stats=dict(connector.stats),
            issues=connector.issues,
            conversations=connector.inventory,
        )
    except Exception as exc:
        status.update(
            status="failed", error_type=type(exc).__name__, counts=dict(totals)
        )
        raise
    finally:
        status_path.write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n")
    print(
        json.dumps(
            {
                "status": status["status"],
                "output": str(root),
                "counts": dict(totals),
                "connector_stats": dict(connector.stats),
                "issues": len(connector.issues),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
