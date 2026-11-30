"""Bound one answer task to its initial validation and at most one repair."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from secrets import token_hex

from analysis.validation import check_answer
from application.knowledge import record_agent_answer
from lake.evidence import snapshots

_MAX_TASKS = 128
_MAX_READ_PAGES = 72
_MAX_VALIDATION_ATTEMPTS = 2  # Initial validation plus one repair.
_CITATION_CONTEXT_CHARS = 120


@dataclass
class _ValidationTask:
    """State for one task, retained after closure to reject further repairs.

    A successful check or the second attempt closes the ticket. Only submit
    fills question/submission, and only after both artifact writes succeed.
    history and result are snapshots, not references to caller-owned payloads.
    """

    validation_id: str = field(default_factory=lambda: token_hex(16))
    attempts: int = 0
    closed: bool = False
    history: list[dict] = field(default_factory=list)
    result: dict = field(default_factory=dict)
    evidence: list[dict] = field(default_factory=list)
    question: str = ""
    submission: dict | None = None


def _citation_context(findings: list[dict], pages: list[dict]) -> list[dict]:
    """Keep read-page context around final quotes, with source-relative offsets.

    Preconditions: findings have passed check_answer against these same pages,
    so each quote has a matching page/version. Crop only inside read pages;
    local quote positions must be shifted by the page's source offset.
    """
    evidence = []
    for finding in findings:
        for cite in finding["evidence"]:
            page = next(
                p
                for p in pages
                if p["item_id"] == cite["item_id"]
                and p["version_sha256"] == cite["version_sha256"]
                and cite["quote"] in p["text"]
            )
            pos = page["text"].index(cite["quote"])
            start = max(0, pos - _CITATION_CONTEXT_CHARS)
            text = page["text"][
                start : pos + len(cite["quote"]) + _CITATION_CONTEXT_CHARS
            ]
            offset = page.get("offset", 0) + start
            end = offset + len(text)
            evidence.append(
                {
                    **page,
                    "text": text,
                    "offset": offset,
                    "next_offset": end if end < page.get("text_chars", end) else None,
                    "excerpt_start": offset,
                }
            )
    return evidence


class AnswerValidation:
    """Read-page history and bounded validation tickets for one MCP process.

    Limits apply to a task within this process, not across server restarts.
    Only remembered pages can support an answer; retrieval previews alone do
    not count as reading. Tickets are process-local handles, not authentication.
    Instances assume serialized calls and are not thread-safe.
    """

    def __init__(self) -> None:
        self._tasks: dict[str, _ValidationTask] = {}
        self._pages: list[dict] = []

    def remember(self, page: dict) -> None:
        """Snapshot an actually read page; keep only the latest 72 pages.

        Error/missing-item results without text are ignored. Copy nested
        provenance so the caller cannot later change a remembered read.
        """
        if "text" not in page:
            return
        self._pages.append(
            {**deepcopy(page), "role": page["provenance"].get("author_role", "unknown")}
        )
        self._pages = self._pages[-_MAX_READ_PAGES:]

    def validate(
        self,
        task_id: str,
        answer: dict,
        *,
        db_path: str | Path,
        validation_id: str = "",
    ) -> dict:
        """Check current read pages, closing on success or the second attempt.

        Args:
            task_id: Stable caller-chosen task name, 1..100 characters.
            answer: Untrusted findings object; checked by the shared validator.
            db_path: Source DB used to discard pages whose versions changed.
            validation_id: Empty on the first attempt. A repair must present
                the handle returned for that same task.

        Returns:
            Findings and issue codes, with a repair_required status after the
            first failed check. Closed tickets reject further checks; a missing
            or incorrect handle does not spend the remaining attempt. An empty
            valid findings list closes as insufficient_evidence.

        Raises:
            ValueError: Task name is invalid, an unknown task presents a handle,
                or this instance has reached its 128-task capacity.
        """
        if not isinstance(task_id, str) or not 1 <= len(task_id) <= 100:
            raise ValueError("task_id must contain 1..100 characters")
        state = self._tasks.get(task_id)
        if state is None:
            if validation_id or len(self._tasks) >= _MAX_TASKS:
                raise ValueError("unknown validation ticket or task limit reached")
            state = _ValidationTask()
            self._tasks[task_id] = state
        elif state.closed or validation_id != state.validation_id:
            return {
                "status": "validation_closed"
                if state.closed
                else "validation_id_required",
                "validation_id": state.validation_id,
                "attempts": state.attempts,
                "repair_allowed": False,
                "findings": [],
            }
        current = snapshots(db_path, list({p["item_id"] for p in self._pages}))
        pages = [
            p
            for p in self._pages
            if p["item_id"] in current
            and p.get("version_sha256") == current[p["item_id"]]["version_sha256"]
        ]
        result = check_answer(answer, pages)
        state.attempts += 1
        state.closed = result["valid"] or state.attempts >= _MAX_VALIDATION_ATTEMPTS
        result = {
            **result,
            "status": (
                ("validated" if result["valid"] else "partial")
                if result["findings"]
                else "insufficient_evidence"
            )
            if state.closed
            else "repair_required",
            "validation_id": state.validation_id,
            "attempts": state.attempts,
            "repair_allowed": not state.closed,
        }
        state.history.append(
            {"answer": deepcopy(answer), "validation": deepcopy(result)}
        )
        state.result = deepcopy(result)
        state.evidence = _citation_context(result["findings"], pages)
        return result

    def submit(
        self,
        task_id: str,
        validation_id: str,
        question: str,
        *,
        db_path: str | Path,
        output: Path | None = None,
    ) -> dict:
        """Save a closed ticket's candidate, without replacing its checked answer.

        Args:
            task_id: Previously checked task in this instance.
            validation_id: That task's returned handle.
            question: Original question whose stripped form has 1..2000
                characters. Repeated submissions must match the original text.
            db_path: Source DB used to recheck the final citations before saving.
            output: Optional derived knowledge directory.

        Returns:
            A detached receipt for an unreviewed candidate. Repeating a successful
            submission with the same ticket/question returns its original receipt
            without writing another run or rechecking subsequent source changes.

        Raises:
            ValueError: The question/ticket is invalid, differs from an earlier
                submission, or sources changed before the first successful save.
            OSError: Persistence fails; cross-file atomicity and deduplication
                after a failed write or process restart are not guaranteed.
        """
        if not isinstance(question, str) or not 1 <= len(question.strip()) <= 2000:
            raise ValueError("question must contain 1..2000 characters")
        state = self._tasks.get(task_id)
        if not state or not state.closed or validation_id != state.validation_id:
            raise ValueError("a closed validation ticket is required")
        if state.submission:
            if state.question != question:
                raise ValueError("submission question differs from existing candidate")
            return deepcopy(state.submission)
        findings = state.result["findings"]
        current = snapshots(
            db_path, list({c["item_id"] for f in findings for c in f["evidence"]})
        )
        if not check_answer({"findings": findings}, list(current.values()))["valid"]:
            raise ValueError(
                "source changed since validation; read and validate a new task"
            )
        saved = record_agent_answer(
            question,
            state.result,
            state.evidence,
            state.history,
            db_path=Path(db_path),
            output=output,
        )
        state.question = question
        state.submission = {
            k: saved[k]
            for k in ("run_id", "status", "review_state", "result_path", "report_path")
        }
        state.submission.update(
            finding_count=len(saved["findings"]), server_model_calls=0
        )
        return deepcopy(state.submission)
