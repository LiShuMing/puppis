"""Unified local retrieval, bounded LLM answers, and review records."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from application.knowledge import feedback, run
from lake.search_config import SearchConfig


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("retrieve", "ask"):
        p = commands.add_parser(name)
        p.add_argument("question")
        p.add_argument("--db", type=Path, required=True)
        p.add_argument("--output", type=Path)
        p.add_argument("--term", dest="terms", action="append")
        p.add_argument("--source")
        p.add_argument("--since-days", type=int)
        p.add_argument("--limit", type=int, default=8)
        p.add_argument("--max-chars", type=int, default=14000)
        p.add_argument(
            "--search-profile", choices=["default", "legacy"], default="default"
        )
        p.add_argument(
            "--diagnostics",
            action="store_true",
            help="save local retrieval diagnostics in the private run file",
        )
        p.add_argument("--rerank", action="store_true")
        p.add_argument("--deduplicate", action="store_true")
        if name == "ask":
            p.add_argument("--execute", action="store_true")
            p.add_argument("--env-file", type=Path, default=Path.home() / ".env")
    p = commands.add_parser("feedback")
    p.add_argument("run_id")
    p.add_argument("verdict", choices=["accepted", "rejected", "needs_more", "revoked"])
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--note", default="")
    p.add_argument("--reviewer", default="local_user")
    p.add_argument(
        "--finding",
        type=int,
        action="append",
        dest="finding_numbers",
        help="review only this finding number (one-based, repeatable); default all findings",
    )
    args = vars(parser.parse_args())
    command = args.pop("command")
    try:
        if command == "feedback":
            result = feedback(**args)
            summary = {
                k: result[k]
                for k in ("run_id", "feedback_id", "verdict", "feedback_path", "effect")
            }
        else:
            args["db_path"] = args.pop("db")
            args["search_config"] = SearchConfig(
                legacy=args.pop("search_profile") == "legacy",
                diagnostics=args.pop("diagnostics"),
                rerank=args.pop("rerank"),
                deduplicate=args.pop("deduplicate"),
            )
            result = run(mode="local" if command == "retrieve" else "llm", **args)
            # Private evidence and answers stay in the result file, not shell logs.
            summary = {
                k: result[k]
                for k in ("run_id", "status", "result_path", "report_path", "metering")
            }
            summary.update(
                evidence_count=result["evidence"]["count"],
                finding_count=len(result["findings"]),
                rejected_findings=result["rejected_findings"],
            )
    except (ValueError, OSError) as exc:
        print(json.dumps({"status": "error", "type": type(exc).__name__}))
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 1 if result.get("status") == "model_error" else 0


if __name__ == "__main__":
    raise SystemExit(main())
