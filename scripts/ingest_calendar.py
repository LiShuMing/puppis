#!/usr/bin/env python3
"""Ingest Calendar → raw → lake. Offline: --fixture. ICS: CALENDAR_ICS_PATH."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from connectors.calendar.adapter import (
    CalendarConfigError,
    CalendarConnector,
    default_fixture_path,
)
from connectors.calendar.google import CalendarAPIConfigError
from lake.db import default_db_path
from lake.diagnostics import record_failure
from lake.ingest import IngestError, ingest_pull_records
from lake.query import pack, search
from lake.raw_store import LocalRawStore, open_raw_store
from lake.sources import source_cursor


def _parse_since(value: str | None) -> datetime | None:
    if not value:
        return None
    if value.endswith("d") and value[:-1].isdigit():
        days = int(value[:-1])
        return datetime.now(UTC) - timedelta(days=days)
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def main() -> int:
    p = argparse.ArgumentParser(
        description="Evidplane: Calendar pull → raw → lake (pack-ready)"
    )
    p.add_argument(
        "--fixture",
        nargs="?",
        const=str(default_fixture_path()),
        default=None,
        help="Offline JSON fixture (default connectors/calendar/demo_pull.json)",
    )
    p.add_argument("--ics", default=None, help="Path to .ics file")
    p.add_argument(
        "--since",
        default=None,
        help="ISO timestamp or Nd (e.g. 30d)",
    )
    p.add_argument("--db", default=None, help="SQLite path")
    p.add_argument("--raw-root", default=None, help="Local raw root (ignored for S3)")
    p.add_argument(
        "--smoke-pack",
        action="store_true",
        help="After ingest, print pack(work) cites for google_calendar",
    )
    p.add_argument(
        "--source-id",
        default="src_google_calendar",
        help="Stable identity for this selected calendar",
    )
    p.add_argument(
        "--resume",
        action="store_true",
        help="Use the stored API sync token; incompatible with --since/fixture/ICS",
    )
    args = p.parse_args()

    store = LocalRawStore(args.raw_root) if args.raw_root else open_raw_store()
    mode = "fixture" if args.fixture is not None else "ics" if args.ics else "api"
    db = args.db or str(default_db_path())
    try:
        if args.resume and (args.since or args.fixture is not None or args.ics):
            raise CalendarConfigError("--resume requires API mode without --since")
        cursor = (
            source_cursor(db, args.source_id, "google_calendar")
            if args.resume
            else None
        )
        if args.fixture is not None:
            connector = CalendarConnector(fixture_path=args.fixture)
            mode = "fixture"
        elif args.ics:
            connector = CalendarConnector(ics_path=args.ics)
            mode = "ics"
        else:
            connector = CalendarConnector(cursor=cursor)
            mode = connector.health().get("mode", "api")
        if args.resume and mode != "api":
            raise CalendarConfigError("--resume requires API mode")
        health = connector.health()
        print("=== health ===")
        print(json.dumps(health, ensure_ascii=False, indent=2))
        since = _parse_since(args.since)
        records = connector.pull(since=since)
    except (RuntimeError, ValueError, OSError, httpx.HTTPError) as exc:
        is_config = isinstance(exc, (CalendarConfigError, CalendarAPIConfigError))
        stage = "config" if is_config else "pull"
        err_uri = record_failure(store, "google_calendar", stage, exc, mode=mode)
        print(f"{stage} failed: {type(exc).__name__}", file=sys.stderr)
        print(f"error_uri: {err_uri or 'not persisted'}", file=sys.stderr)
        return 2 if is_config else 1

    print(f"\n=== pull ({mode}) ===")
    print(
        json.dumps(
            {
                "count": len(records),
                "ids": [r.item_id for r in records],
                "titles": [r.title for r in records],
            },
            ensure_ascii=False,
            indent=2,
        )
    )

    try:
        result = ingest_pull_records(
            records,
            raw_store=store,
            source_id=args.source_id,
            connector_id="google_calendar",
            cursor=connector.next_cursor if mode == "api" else None,
            db_path=db,
            config={"mode": mode, "since": args.since},
        )
    except IngestError as exc:
        print(f"ingest failed: {exc}", file=sys.stderr)
        print(f"error_uri: {exc.error_uri or 'not persisted'}", file=sys.stderr)
        return 1

    print("\n=== ingest ===")
    print(
        json.dumps(
            {
                "db": result["db"],
                "upserted": result["upserted"],
                "by_connector": result["by_connector"],
                "raw_root": result["raw_root"],
                "raw_uri_count": len(result.get("raw_uris") or []),
            },
            ensure_ascii=False,
            indent=2,
        )
    )

    if args.smoke_pack:
        s = search(source="google_calendar", since_days=30, limit=10, db_path=db)
        pk = pack(template="work", since_days=30, budget_tokens=3000, db_path=db)
        cal_cites = [
            c
            for c in pk.get("cites") or []
            if c.get("connector_id") == "google_calendar"
        ]
        print("\n=== smoke pack ===")
        print(
            json.dumps(
                {
                    "search_calendar_count": s["count"],
                    "pack_item_count": pk.get("item_count"),
                    "calendar_cites": [
                        {"item_id": c["item_id"], "title": c["title"]}
                        for c in cal_cites
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        if s["count"] < 1:
            print("SMOKE FAIL: no google_calendar items in lake", file=sys.stderr)
            return 1
        print("\nINGEST SMOKE OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
