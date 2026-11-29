#!/usr/bin/env python3
"""Ingest local Markdown directories -> raw -> lake (incremental + safe tombstone)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from connectors.local_md.adapter import (
    LocalMarkdownConfigError,
    LocalMarkdownConnector,
)
from lake.db import default_db_path
from lake.ingest import (
    IngestError,
    ingest_pull_records,
    reconcile_source_tombstones,
)
from lake.query import pack, search
from lake.raw_store import LocalRawStore, open_raw_store


def _parse_since(value: str | None) -> datetime | None:
    if not value:
        return None
    if value.endswith("d") and value[:-1].isdigit():
        return datetime.now(UTC) - timedelta(days=int(value[:-1]))
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Evidplane: Local Markdown directory pull -> raw -> lake"
    )
    parser.add_argument(
        "--root",
        action="append",
        default=None,
        help="Local Markdown directory (repeatable; overrides EVIDPLANE_MD_ROOTS and EVIDPLANE_MD_ROOTS_FILE)",
    )
    parser.add_argument("--since", default=None, help="ISO timestamp or Nd (e.g. 30d)")
    parser.add_argument("--db", default=None, help="SQLite path")
    parser.add_argument("--raw-root", default=None, help="Local raw root")
    parser.add_argument(
        "--smoke-pack",
        action="store_true",
        help="Run a search + all-time pack check after ingest",
    )
    parser.add_argument("--query", default=None, help="Optional topic query for --smoke-pack")
    args = parser.parse_args()

    try:
        connector = LocalMarkdownConnector(roots=args.root)
        health = connector.health()
        print("=== health ===")
        print(json.dumps(health, ensure_ascii=False, indent=2))
        connector.pull(since=_parse_since(args.since))
    except LocalMarkdownConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    store = LocalRawStore(Path(args.raw_root).expanduser()) if args.raw_root else open_raw_store()
    db = args.db or str(default_db_path())

    totals = {
        "upserted": 0,
        "inserted": 0,
        "updated": 0,
        "unchanged": 0,
        "removed": 0,
        "failed": 0,
        "roots": [],
    }
    for index, err in enumerate(connector.last_errors):
        store.write_error(
            "local_md",
            f"cli_sync_{os.urandom(6).hex()}_{index}",
            err,
        )
    totals["failed"] = len(connector.last_errors)

    had_accessible_root = False
    for root_res in connector.last_root_results:
        source_id = root_res["source_id"]
        records = root_res["records"]
        if records or root_res["complete"]:
            had_accessible_root = True
        try:
            res = (
                ingest_pull_records(
                    records,
                    raw_store=store,
                    source_id=source_id,
                    db_path=db,
                    config={"mode": "local_dir", "alias": root_res["alias"]},
                    skip_unchanged=True,
                )
                if records
                else {"upserted": 0, "inserted": 0, "updated": 0, "unchanged": 0}
            )
        except IngestError as exc:
            print(f"ingest failed: {exc}", file=sys.stderr)
            return 1
        removed = (
            reconcile_source_tombstones(
                source_id, root_res["active_item_ids"], db_path=db
            )
            if root_res["complete"]
            else 0
        )
        for key in ("upserted", "inserted", "updated", "unchanged"):
            totals[key] += int(res[key])
        totals["removed"] += removed
        totals["roots"].append(
            {
                "alias": root_res["alias"],
                "source_id": source_id,
                "complete": root_res["complete"],
                "upserted": res["upserted"],
                "inserted": res["inserted"],
                "updated": res["updated"],
                "unchanged": res["unchanged"],
                "removed": removed,
                "failed": len(root_res["errors"]),
            }
        )

    print("\n=== ingest ===")
    print(json.dumps(totals, ensure_ascii=False, indent=2))
    if not had_accessible_root and totals["failed"]:
        return 1

    if args.smoke_pack:
        found = search(q=args.query, source="local_md", limit=5, db_path=db)
        pk = pack(
            template="work",
            budget_tokens=3000,
            q=args.query,
            source="local_md",
            all_time=True,
            db_path=db,
        )
        print("\n=== smoke pack ===")
        print(
            json.dumps(
                {
                    "search_total": found["total"],
                    "pack_item_count": pk["item_count"],
                    "pack_token_estimate": pk["token_estimate"],
                    "pack_budget_tokens": pk["budget_tokens"],
                    "top_cites": [
                        {
                            "item_id": c["item_id"],
                            "title": c["title"],
                            "collection": c.get("collection"),
                            "section": c.get("section"),
                        }
                        for c in pk["cites"][:5]
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        if pk["token_estimate"] > pk["budget_tokens"]:
            print("SMOKE FAIL: pack exceeds budget_tokens", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
