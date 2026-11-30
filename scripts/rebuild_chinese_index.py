"""Explicitly build a local derived index; never pulls data or calls a model."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lake.chinese_index import rebuild


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--timeout-seconds", type=float, default=120)
    args = parser.parse_args()
    print(json.dumps(rebuild(args.db, timeout_seconds=args.timeout_seconds), indent=2))


if __name__ == "__main__":
    main()
