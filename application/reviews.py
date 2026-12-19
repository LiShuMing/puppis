"""Explicit user review and source-version checks for the derived index."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from norma.security import Redactor

from analysis.artifacts import write_json
from analysis.validation import check_answer
from lake.evidence import snapshots
from lake.knowledge_index import record_review

_REDACTOR = Redactor()
_SECRET_REPLACEMENT = "[REDACTED_SECRET]"


def feedback(
    run_id: str,
    verdict: str,
    *,
    output: Path,
    note: str = "",
    reviewer: str = "local_user",
    finding_numbers: list[int] | None = None,
) -> dict:
    """Record an explicitly requested human review in the derived knowledge index.

    Args:
        run_id: Saved run's 32-character lowercase hexadecimal ID.
        verdict: accepted, rejected, needs_more or revoked. The caller must obtain
            the user's judgment; this function cannot authenticate that judgment.
        output: Derived knowledge directory containing the run and review index.
        note: Optional explanation, at most 2000 characters; credential patterns
            are redacted before persistence.
        reviewer: Caller-supplied display name, not an authenticated identity.
        finding_numbers: Distinct one-based report numbers to review. None
            selects all findings; an empty list is invalid.

    Returns:
        A new review event with its ID and JSON path. Source data and the saved
        candidate are unchanged. Only accepted findings enter active knowledge.

    Raises:
        ValueError: Review input or selection is invalid, the run is absent, or
            acceptance cannot be bound to still-valid source versions.
        OSError: Reading the run or writing the review artifact fails. The index
            transaction may already be committed if the JSON write fails.
    """
    if not re.fullmatch(r"[a-f0-9]{32}", run_id):
        raise ValueError("invalid run_id")
    if (
        verdict not in {"accepted", "rejected", "needs_more", "revoked"}
        or len(note) > 2000
    ):
        raise ValueError("invalid feedback verdict/note")
    if not isinstance(reviewer, str) or not 1 <= len(reviewer.strip()) <= 100:
        raise ValueError("reviewer must contain 1..100 characters")
    root = Path(output).resolve()
    path = root / "runs" / f"{run_id}.json"
    if not path.is_file():
        raise ValueError("run not found in this knowledge directory")
    saved = json.loads(path.read_text(encoding="utf-8"))
    findings = saved.get("findings", [])
    if finding_numbers is not None and (
        not isinstance(finding_numbers, list)
        or not finding_numbers
        or len(finding_numbers) > len(findings)
        # bool is an int subclass, but True must not select report finding 1.
        or any(
            type(n) is not int or not 1 <= n <= len(findings) for n in finding_numbers
        )
        or len(set(finding_numbers)) != len(finding_numbers)
    ):
        raise ValueError("finding_numbers must be distinct one-based finding numbers")
    selected = (
        [findings[n - 1] for n in finding_numbers]
        if finding_numbers is not None
        else findings
    )
    db = Path(saved.get("source_db", root.parent / "lake.db"))
    if verdict == "accepted":
        # Acceptance is a human decision, but cannot promote stale citations.
        if not selected or not all(
            c.get("version_sha256") for f in selected for c in f["evidence"]
        ):
            raise ValueError(
                "acceptance requires version-bound findings; regenerate this run"
            )
        current = snapshots(db, [c["item_id"] for f in selected for c in f["evidence"]])
        checked = check_answer({"findings": selected}, list(current.values()))
        if not checked["valid"]:
            raise ValueError(
                "sources changed or citations invalid; regenerate and review"
            )
    value = {
        "run_id": run_id,
        "feedback_id": uuid4().hex,
        "verdict": verdict,
        "finding_numbers": sorted(finding_numbers)
        if finding_numbers is not None
        else None,
        "reviewer": reviewer,
        "reviewer_identity": "caller_supplied; not_authenticated",
        "note": _REDACTOR.redact_text(note, replacement=_SECRET_REPLACEMENT),
        "created_at": datetime.now(UTC).isoformat(),
        "effect": "reviewed_index_only; source_unchanged; semantics_remain_user_judgment",
        "retrieval_event_id": saved.get("evidence", {})
        .get("retrieval_event", {})
        .get("event_id"),
    }
    path = root / "feedback" / run_id / f"{value['feedback_id']}.json"
    value["feedback_path"] = str(path)
    # SQLite commits the event and index update together. Its JSON archive is a
    # separate write; raising afterward does not roll back that committed review.
    record_review(root / "index.sqlite3", value, findings, db)
    write_json(path, value)
    return value
