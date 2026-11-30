#!/usr/bin/env python3
"""Explicit evidence-only export and restore; never chooses a private DB implicitly."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lake.archive import export_archive, restore_archive
from lake.raw_store import LocalRawStore


def main() -> int:
    """Require all data locations and publish only into a new directory."""
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    export = sub.add_parser("export")
    export.add_argument("--db", required=True)
    export.add_argument("--raw-root", required=True)
    export.add_argument("--output", required=True)
    restore = sub.add_parser("restore")
    restore.add_argument("--archive", required=True)
    restore.add_argument("--output", required=True)
    args = parser.parse_args()
    if args.action == "export":
        result = export_archive(args.db, LocalRawStore(args.raw_root), args.output)
    else:
        result = restore_archive(args.archive, args.output)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
