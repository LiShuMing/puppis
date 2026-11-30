"""Freeze real retrieval candidates and generate human review tasks; no API calls.

No model or heuristic supplies relevance or statement-meaning ground truth.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from analysis.artifacts import write_json
from application.retrieval import retrieve_context
from lake.evidence import snapshots


def file_hash(path):
    value = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def evaluate(db: Path, questions: Path, output: Path):
    if questions.stat().st_size > 65536:
        raise ValueError("question set too large")
    suite = json.loads(questions.read_text())
    cases = suite["questions"]
    if not isinstance(cases, list) or not 1 <= len(cases) <= 30:
        raise ValueError("question count must be 1..30")
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    before = file_hash(db)
    write_json(output / "questions.json", suite)
    results, reviews = [], []
    for case in cases:
        bundle = retrieve_context(case["question"], terms=case["terms"], db_path=db)
        current = snapshots(db, [i["item_id"] for i in bundle["items"]])
        rows = []
        for item in bundle["items"]:
            rows.append(
                {**item, "version_sha256": current[item["item_id"]]["version_sha256"]}
            )
        roles = sorted({i["role"] for i in rows})
        results.append(
            {
                "id": case["id"],
                "evidence": rows,
                "retrieved_roles": roles,
                "target_role_coverage": all(r in roles for r in case["target_roles"])
                if case["target_roles"]
                else None,
                "expected_empty_pass": not rows if case.get("expect_empty") else None,
                "warnings": bundle["warnings"],
            }
        )
        reviews.append(
            {
                "id": case["id"],
                "reviewer": None,
                "candidate_relevance": [
                    {
                        "item_id": i["item_id"],
                        "version_sha256": i["version_sha256"],
                        "relevant": None,
                    }
                    for i in rows
                ],
                "missed_item_ids": None,
                "statements_supported": None,
                "role_meaning_correct": None,
                "date_meaning_correct": None,
                "notes": "待人工审阅；角色覆盖不等于相关性；本次未生成回答，不能评估陈述准确率。",
            }
        )
    unchanged = before == file_hash(db)
    summary = {
        "schema_version": 1,
        "questions": len(cases),
        "question_set_sha256": file_hash(questions),
        "source_db_sha256": before,
        "source_db_unchanged": unchanged,
        "target_role_cases": sum(bool(c["target_roles"]) for c in cases),
        "target_role_coverage_cases": sum(
            r["target_role_coverage"] is True for r in results
        ),
        "empty_cases_passed": sum(r["expected_empty_pass"] is True for r in results),
        "model_calls": 0,
        "relevance_precision": None,
        "recall": None,
        "literal_citation_accuracy": None,
        "statement_accuracy": None,
        "human_review": "pending",
        "results": results,
    }
    write_json(output / "result.json", summary)
    write_json(output / "review-template.json", {"reviews": reviews})
    print(
        json.dumps(
            {k: v for k, v in summary.items() if k != "results"}, ensure_ascii=False
        )
    )
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument(
        "--questions", type=Path, default=ROOT / "eval/real_questions.json"
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    raise SystemExit(
        0
        if evaluate(args.db, args.questions, args.output)["source_db_unchanged"]
        else 1
    )
