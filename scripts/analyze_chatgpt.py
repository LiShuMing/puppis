#!/usr/bin/env python3
"""Plan or execute a bounded pilot using whitelisted LLM_ configuration."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from analysis.chatgpt import run_pilot
from analysis.config import load_config


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, default=Path.home() / ".env")
    parser.add_argument("--sample", type=int, default=10)
    parser.add_argument("--max-calls", type=int, default=21)
    parser.add_argument("--max-input-chars", type=int, default=150000)
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Send selected excerpts to configured endpoint",
    )
    args = parser.parse_args()
    if not args.db.is_file():
        parser.error("input database does not exist")
    result = run_pilot(
        args.db.resolve(),
        args.output.resolve(),
        load_config(args.env_file),
        count=args.sample,
        execute=args.execute,
        max_calls=args.max_calls,
        max_input_chars=args.max_input_chars,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status", "complete") == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
