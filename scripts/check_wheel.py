#!/usr/bin/env python3
"""Verify installed resource inputs and absence of private/worktree data in a wheel."""

from __future__ import annotations

import argparse
import zipfile
from pathlib import Path


def main() -> int:
    """Check the exact selected build artifact, without importing from the checkout."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    args = parser.parse_args()
    with zipfile.ZipFile(args.wheel) as archive:
        names = set(archive.namelist())
        required = {
            "lake/schema.sql",
            "lake/archive.py",
            "lake/raw_objects.py",
            "lake/chunk_index.py",
            "lake/query_constraints.py",
            "lake/vector_index.py",
            "lake/reranking.py",
            "analysis/local_embeddings.py",
            "application/semantic.py",
            "application/retrieval_events.py",
            "connectors/notion/demo_pull.json",
            "connectors/calendar/demo_pull.json",
            "connectors/calendar/demo.ics",
            "serve/mcp_server.py",
            "application/mcp_server.py",
            "console/static/index.html",
        }
        missing = required - names
        if missing:
            raise ValueError(f"wheel lacks required resources: {sorted(missing)}")
        forbidden = {
            name
            for name in names
            if any(
                part in {"data", ".env", ".git", ".venv", "tests"}
                for part in Path(name).parts
            )
        }
        if forbidden:
            raise ValueError("wheel includes private or development-only data")
    print(f"wheel resources verified: {args.wheel.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
