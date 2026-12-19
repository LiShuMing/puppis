"""One question/evidence/answer/review contract, with explicit model execution."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from norma.security import Redactor

from analysis import qa
from analysis.artifacts import write_json, write_text
from analysis.config import load_config
from analysis.qa import ANSWER_SYSTEM, QUERY_SYSTEM, REPAIR_SYSTEM, QAClient
from analysis.validation import check_answer
from application import reviews
from application.reports import render_run_report
from application.retrieval import retrieve_context as retrieve
from lake.db import default_db_path
from lake.evidence import snapshots
from lake.retrieval import query_terms
from lake.search_config import SearchConfig

# Keep the established CLI/MCP review entry point compatible.
feedback = reviews.feedback
_REDACTOR = Redactor()
_SECRET_REPLACEMENT = "[REDACTED_SECRET]"


def _persist_run(result: dict, root: Path) -> dict:
    """Store a private candidate and report; the two files are not a transaction."""
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    path = root / "runs" / f"{result['run_id']}.json"
    result["result_path"] = str(path)
    result["report_path"] = str(path.with_suffix(".md"))
    write_json(path, result)
    write_text(path.with_suffix(".md"), render_run_report(result))
    return result


def record_agent_answer(
    question: str,
    validation: dict,
    evidence: list[dict],
    attempts: list[dict],
    *,
    db_path: Path,
    output: Path | None = None,
) -> dict:
    """Save an external agent candidate in the same review contract as ask.

    Args:
        question: The actual question submitted by the external agent.
        validation: Final result of the session's shared citation check.
        evidence: Read-page excerpts supporting the final findings.
        attempts: Original answers and validation outcomes, including failures.
        db_path: Source database; used to identify the candidate's provenance.
        output: Derived knowledge directory, defaulting to the DB's sibling
            knowledge directory. The source database is not modified.

    Returns:
        A redacted, unreviewed candidate with JSON and Markdown artifact paths.
        server_model_calls=0 describes this save, not the external agent's usage.

    Raises:
        OSError: Candidate or report persistence fails; a JSON record may already
            exist if writing its report fails.

    Called only after the validation session rechecks source versions. This
    function does not authenticate that session or grant human acceptance.
    """
    root = Path(output or Path(db_path).parent / "knowledge").resolve()
    result = {
        "schema_version": 2,
        "run_id": uuid4().hex,
        "created_at": datetime.now(UTC).isoformat(),
        "source_db": str(Path(db_path).resolve()),
        "mode": "external_agent",
        "status": validation["status"],
        "question": question,
        "findings": validation["findings"],
        "rejected_findings": validation["rejected"],
        "validation_attempts": attempts,
        "review_state": "unreviewed",
        "evidence": {
            "items": evidence,
            "count": len(evidence),
            "retrieval": "client_read_pages",
        },
        "gaps": ["程序校验未通过的要点未保存为有效发现。"]
        if validation["rejected"]
        else [],
        "metering": {"server_model_calls": 0, "external_agent_usage": "not_reported"},
    }
    gaps = attempts[-1]["answer"].get("gaps", []) if attempts else []
    if isinstance(gaps, list):
        result["gaps"].extend(g[:1000] for g in gaps[:6] if isinstance(g, str))
    if result["status"] == "validated":
        result["status"] = "answered"
    result = json.loads(
        _REDACTOR.redact_text(
            json.dumps(result, ensure_ascii=False),
            replacement=_SECRET_REPLACEMENT,
        )
    )
    # Redaction must never turn a saved placeholder into a supposedly valid quote.
    checked = check_answer(
        {"findings": result["findings"]}, result["evidence"]["items"]
    )
    if not checked["valid"]:
        result["findings"] = checked["findings"]
        result["rejected_findings"] += checked["rejected"]
        result["status"] = "partial" if checked["findings"] else "insufficient_evidence"
    return _persist_run(result, root)


def _answer_with_repair(client: QAClient, result: dict, db: Path) -> None:
    """Mutate result with a checked answer and at most one repair.

    Keep the first answer and validation even when repair fails. This checks
    literal quotes and roles; it does not establish that a statement follows
    from those quotes. Model usage is recorded by the caller's finally block.
    """
    question = result["question"]
    bundle = result["evidence"]
    payload = client.complete(
        ANSWER_SYSTEM,
        {
            "question": question,
            "evidence": bundle["items"],
            "reviewed_knowledge": bundle.get("reviewed_knowledge", []),
        },
        max_tokens=2200,
    )
    current = snapshots(db, [i["item_id"] for i in bundle["items"]])
    excerpts = [
        {**i, "version_sha256": current[i["item_id"]]["version_sha256"]}
        for i in bundle["items"]
        if i["item_id"] in current
        and i["text"] in current[i["item_id"]]["text"]
        and i["role"] == current[i["item_id"]]["role"]
    ]
    validation = check_answer(payload, excerpts)
    result["validation_attempts"].append({"answer": payload, "validation": validation})
    result["initial_rejected_findings"] = validation["rejected"]
    if not validation["valid"]:
        try:
            repaired = client.complete(
                REPAIR_SYSTEM,
                {
                    "question": question,
                    "evidence": bundle["items"],
                    "previous_answer": payload,
                    "validation": validation,
                },
                max_tokens=2200,
            )
            payload = repaired
            validation = check_answer(payload, excerpts)
            result["validation_attempts"].append(
                {"answer": payload, "validation": validation}
            )
        except (
            RuntimeError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            OSError,
        ) as exc:
            result["repair_error"] = {
                "type": type(exc).__name__,
                "message": "一次修复未完成；保留初次校验结果。",
            }
    result["findings"] = validation["findings"]
    result["rejected_findings"] = validation["rejected"]
    result["status"] = (
        ("partial" if not validation["valid"] else "answered")
        if validation["findings"]
        else "insufficient_evidence"
    )
    gaps = payload.get("gaps", [])
    result["gaps"] = (
        [g[:1000] for g in gaps[:6] if isinstance(g, str)]
        if isinstance(gaps, list)
        else []
    )
    if not validation["valid"] or not validation["findings"]:
        result["gaps"].append(
            "仍有未通过校验的要点或证据不足，请补充资料；不再自动修复。"
        )


def run(
    question: str,
    *,
    mode: str = "local",
    execute: bool = False,
    terms: list[str] | None = None,
    source: str | None = None,
    since_days: int | None = None,
    limit: int = 8,
    max_chars: int = 14000,
    db_path: str | Path | None = None,
    output: Path | None = None,
    env_file: Path | None = None,
    search_config: SearchConfig | None = None,
) -> dict:
    """Retrieve evidence and save a plan or a bounded model-generated candidate.

    Args:
        question: Question to retrieve context for and optionally answer.
        mode: local retrieves only; llm plans unless execute is also true.
        execute: Explicit opt-in to send bounded excerpts to the configured model.
        terms: Optional search terms; skip model query planning when supplied.
        source: Optional connector identifier, applied to all evidence.
        since_days: Optional age cutoff for original and reviewed evidence.
        limit: Maximum evidence pages, from 1 to 20.
        max_chars: Evidence JSON character budget, from 2000 to 20000; not tokens.
        db_path: Existing source database, or the configured default.
        output: Derived artifact directory; defaults to the DB's sibling
            knowledge directory. Its root permissions are set to 0700.
        env_file: Allowlisted model configuration file; read only on execution.
        search_config: Optional local retrieval configuration, shared by initial
            retrieval and the executed model's expanded-query retrieval.

    Returns:
        An unreviewed run, including evidence, validation attempts, request
        counters and artifact paths. Handled execution errors use model_error;
        a valid citation alone never means user acceptance or semantic accuracy.

    Raises:
        ValueError: Mode/execute disagree, retrieval bounds are invalid, or the
            source database is missing.
        OSError: Creating or writing derived artifacts fails. JSON/report writes
            are separate; an error can leave a partial set of files.
    """
    if mode not in {"local", "llm"} or (execute and mode != "llm"):
        raise ValueError("use mode=llm to execute model calls")
    db = Path(db_path or default_db_path()).resolve()
    root = Path(output or db.parent / "knowledge").resolve()
    bundle = retrieve(
        question,
        terms=terms,
        source=source,
        since_days=since_days,
        limit=limit,
        max_chars=max_chars,
        db_path=db,
        knowledge_root=root,
        config=search_config,
    )
    # Secure the root itself: mkdir(parents=True) only applies mode to its leaf.
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    result = {
        "schema_version": 2,
        "source_db": str(db),
        "validation_attempts": [],
        "run_id": uuid4().hex,
        "created_at": datetime.now(UTC).isoformat(),
        "mode": mode,
        "status": "retrieved" if mode == "local" else "planned",
        "question": question,
        "evidence": bundle,
        "findings": [],
        "gaps": [],
        "rejected_findings": 0,
        "review_state": "unreviewed",
        "execution_plan": {
            "max_model_calls": qa.MAX_MODEL_CALLS,
            "max_input_chars": qa.MAX_INPUT_CHARS,
            "steps": [
                "query_terms",
                "local_retrieval",
                "cited_answer",
                "validate",
                "repair_at_most_once",
            ],
            "external_web_search": False,
        },
        "metering": {
            "calls": 0,
            "cache_hits": 0,
            "unknown_usage_calls": 0,
            "usage": {},
        },
    }
    if mode == "llm" and execute:
        client = None
        secret = ""
        try:
            config = load_config(env_file or Path.home() / ".env")
            secret = config.api_key
            client = QAClient(config, root)
            # Explicit terms skip the planner; one repair may still be needed.
            expanded = terms
            if expanded is None:
                planned = client.complete(
                    QUERY_SYSTEM, {"question": question}, max_tokens=500
                )
                expanded = planned.get("terms")
                if not isinstance(expanded, list) or not expanded:
                    raise ValueError("model returned no search terms")
                expanded = query_terms(question, expanded)
            bundle = retrieve(
                question,
                terms=expanded,
                source=source,
                since_days=since_days,
                limit=limit,
                max_chars=max_chars,
                db_path=db,
                knowledge_root=root,
                config=search_config,
            )
            # Persist exactly the redacted evidence supplied to the answering model.
            bundle = json.loads(
                _REDACTOR.redact_text(
                    json.dumps(bundle, ensure_ascii=False),
                    extra_secrets=[secret] if secret else (),
                    replacement=_SECRET_REPLACEMENT,
                )
            )
            result["evidence"] = bundle
            if not bundle["items"]:
                result["status"] = "insufficient_evidence"
                result["gaps"] = ["本次检索未找到证据，请调整检索词或补充资料。"]
            else:
                _answer_with_repair(client, result, db)
        except (
            RuntimeError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            OSError,
        ) as exc:
            result["status"] = "model_error"
            # Do not serialize exception messages: they may contain private model output.
            result["error"] = {
                "type": type(exc).__name__,
                "message": "模型任务未完成，保留本地证据；没有自动重试。",
            }
        finally:
            if client:
                result["metering"] = client.stats()
            result = json.loads(
                _REDACTOR.redact_text(
                    json.dumps(result, ensure_ascii=False),
                    extra_secrets=[secret] if secret else (),
                    replacement=_SECRET_REPLACEMENT,
                )
            )
    else:
        result = json.loads(
            _REDACTOR.redact_text(
                json.dumps(result, ensure_ascii=False),
                replacement=_SECRET_REPLACEMENT,
            )
        )
    return _persist_run(result, root)
