#!/usr/bin/env python3
"""Explicitly rebuild version-bound chunks; never initializes a missing source DB."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lake.chunk_index import ChunkConfig, rebuild


def main() -> int:
    """Require the exact selected source database and bounded chunk settings."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--size", type=int, default=800)
    parser.add_argument("--overlap", type=int, default=120)
    args = parser.parse_args()
    print(
        json.dumps(
            rebuild(args.db, config=ChunkConfig(args.size, args.overlap)), indent=2
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
