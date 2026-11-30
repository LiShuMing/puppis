"""Evidence isolation, Chinese retrieval, API bounds, and auditable review."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from application.knowledge import feedback, run
from application.validation import AnswerValidation
from connectors.base import PullRecord
from lake.ingest import ingest_pull_records
from lake.query import read_entry, retrieve
from lake.versioned_raw_store import VersionedLocalRawStore


def test_validation_sessions_do_not_share_pages_or_task_state(library):
    first, second = AnswerValidation(), AnswerValidation()
    first.remember(read_entry("u", db_path=library))
    answer = {"findings": [finding()]}
    valid = first.validate("same-task", answer, db_path=library)
    unread = second.validate("same-task", answer, db_path=library)
    assert valid["status"] == "validated"
    assert unread["status"] == "repair_required"
    assert unread["issues"][0]["code"] == "source_not_read"
    assert valid["validation_id"] != unread["validation_id"]
    foreign = second.validate(
        "same-task", answer, db_path=library, validation_id=valid["validation_id"]
    )
    assert foreign["status"] == "validation_id_required"
    assert foreign["attempts"] == 1


def test_validation_owns_read_provenance_and_submission_receipts(library):
    validator = AnswerValidation()
    page = read_entry("u", db_path=library)
    validator.remember(page)
    page["provenance"]["author_role"] = "assistant"
    checked = validator.validate(
        "owned-state", {"findings": [finding()]}, db_path=library
    )
    candidate = validator.submit(
        "owned-state", checked["validation_id"], "SQL", db_path=library
    )
    saved = json.loads(Path(candidate["result_path"]).read_text())
    assert saved["evidence"]["items"][0]["provenance"]["author_role"] == "user"
    run_id = candidate["run_id"]
    candidate["run_id"] = "caller mutation"
    repeated = validator.submit(
        "owned-state", checked["validation_id"], "SQL", db_path=library
    )
    assert repeated["run_id"] == run_id
    repeated["run_id"] = "another mutation"
    assert (
        validator.submit(
            "owned-state", checked["validation_id"], "SQL", db_path=library
        )["run_id"]
        == run_id
    )
    assert len(list(Path(repeated["result_path"]).parent.glob("*.json"))) == 1


@pytest.fixture
def library(tmp_path):
    db = tmp_path / "lake.db"
    records = []
    for key, role, text, at in [
        ("u", "user", "请解释优化器如何处理 SQL 聚合。", "2024-01-01T00:00:00Z"),
        (
            "a",
            "assistant",
            "建议对优化器进行分组聚合改写评估。",
            "2024-01-01T00:01:00Z",
        ),
        ("other", "user", "日历提醒", "2026-10-30T00:00:00Z"),
    ]:
        records.append(
            PullRecord(
                item_id=key,
                connector_id="chatgpt_export",
                kind=f"{role}_message",
                title="Synthetic",
                url=f"https://example.invalid/{key}",
                captured_at=at,
                text=text,
                raw={"text": text},
                provenance={
                    "source": "agent" if role == "assistant" else "platform",
                    "author_role": role,
                    "conversation_id": "test_turn" if key in {"u", "a"} else "other",
                    "sequence": 0 if key == "u" else 1,
                    "human_reviewed": False,
                },
            )
        )
    ingest_pull_records(
        records, db_path=db, raw_store=VersionedLocalRawStore(tmp_path / "raw")
    )
    return db


def configure(tmp_path):
    path = tmp_path / "config"
    path.write_text(
        "LLM_BASE_URL=https://example.invalid/v1\n"
        "LLM_API_KEY=sk-private-test-value\nLLM_MODEL=mock\n"
    )
    return path


def finding(role="user_explicit", key="u", quote="请解释优化器如何处理 SQL 聚合。"):
    return {
        "category": "知识主题",
        "statement": "用户曾询问 SQL 聚合优化。",
        "basis": role,
        "confidence": "high",
        "evidence": [{"item_id": key, "quote": quote}],
    }


def mock_model(monkeypatch, responder):
    original = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: original(transport=httpx.MockTransport(responder), **kw),
    )


def response(value):
    return httpx.Response(
        200,
        json={
            "choices": [
                {"finish_reason": "stop", "message": {"content": json.dumps(value)}}
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
        },
    )


def test_chinese_substring_provenance_budget_and_time_filter(library):
    result = retrieve("优化器", db_path=library, max_chars=2000)
    assert {r["item_id"] for r in result["items"]} == {"u", "a"}
    assert result["evidence_chars"] <= 2000
    assert {r["role"] for r in result["items"]} == {"user", "assistant"}
    assert retrieve("优化器", since_days=1, db_path=library)["count"] == 0
    assert retrieve("优化器", source="notion", db_path=library)["count"] == 0


def test_missing_database_is_not_created_or_seeded(tmp_path):
    path = tmp_path / "missing.db"
    with pytest.raises(ValueError, match="does not exist"):
        retrieve("SQL", db_path=path)
    assert not path.exists()


def test_query_terms_drop_presentation_requirements():
    from lake.retrieval import query_terms

    assert query_terms("SQL优化主题", ["SQL优化", "提问", "助手建议", "SQL"]) == [
        "SQL",
        "优化",
    ]


def test_assistant_match_includes_its_user_question(library):
    result = retrieve("分组聚合", db_path=library)
    assert {item["role"] for item in result["items"]} == {"user", "assistant"}
    user = next(item for item in result["items"] if item["role"] == "user")
    assert user["selection_reason"] == "preceding_user_context"
    assert user["context_for"] == "a"


def test_read_entry_paginates_without_database_writes(library):
    from lake.query import read_entry

    before = library.read_bytes()
    first = read_entry("u", max_chars=8, db_path=library)
    second = read_entry(
        "u", offset=first["next_offset"], max_chars=200, db_path=library
    )
    assert first["text"] + second["text"] == "请解释优化器如何处理 SQL 聚合。"
    assert second["next_offset"] is None
    assert first["provenance"]["author_role"] == "user"
    assert library.read_bytes() == before


def test_local_and_plan_do_not_load_config_or_call_model(
    library, tmp_path, monkeypatch
):
    monkeypatch.setattr(httpx, "Client", lambda **kw: pytest.fail("unexpected network"))
    before = library.read_bytes()
    local = run("优化器", db_path=library)
    plan = run(
        "优化器", mode="llm", db_path=library, env_file=tmp_path / "does-not-exist"
    )
    assert local["evidence"] == plan["evidence"]
    assert plan["status"] == "planned" and plan["metering"]["calls"] == 0
    assert library.read_bytes() == before
    assert Path(plan["result_path"]).stat().st_mode & 0o777 == 0o600
    assert Path(plan["result_path"]).parent.parent.stat().st_mode & 0o777 == 0o700


def test_expansion_answer_rejection_cache_and_review(library, tmp_path, monkeypatch):
    calls = []

    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return response({"terms": ["优化器", "SQL"]})
        return response(
            {
                "findings": [
                    finding(),
                    finding(key="a", quote="建议对优化器进行分组聚合改写评估。"),
                    finding(key="invented"),
                ],
                "gaps": [],
            }
        )

    mock_model(monkeypatch, respond)
    config = configure(tmp_path)
    out = tmp_path / "knowledge"
    result = run(
        "我以前问过什么优化问题？",
        mode="llm",
        execute=True,
        db_path=library,
        output=out,
        env_file=config,
    )
    assert result["status"] == "partial"
    assert len(result["findings"]) == 1 and result["rejected_findings"] == 2
    assert result["metering"]["calls"] == 3
    assert result["metering"]["usage"]["total_tokens"] == 90
    again = run(
        "我以前问过什么优化问题？",
        mode="llm",
        execute=True,
        db_path=library,
        output=out,
        env_file=config,
    )
    assert again["metering"]["calls"] == 0 and again["metering"]["cache_hits"] == 3
    before = library.read_bytes(), Path(result["result_path"]).read_bytes()
    review = feedback(result["run_id"], "needs_more", output=out, note="补充范围")
    assert review["verdict"] == "needs_more"
    assert before == (library.read_bytes(), Path(result["result_path"]).read_bytes())
    assert "sk-private-test-value" not in json.dumps(result)
    with pytest.raises(ValueError):
        feedback("../escape", "accepted", output=out)


def test_no_evidence_skips_answer_and_timeout_tracks_unknown(
    library, tmp_path, monkeypatch
):
    def unexpected(request):
        pytest.fail("no answer call expected for empty evidence")

    mock_model(monkeypatch, unexpected)
    config = configure(tmp_path)
    empty = run(
        "unfindable",
        mode="llm",
        execute=True,
        terms=["unfindable"],
        db_path=library,
        env_file=config,
    )
    assert (
        empty["status"] == "insufficient_evidence" and empty["metering"]["calls"] == 0
    )

    def timeout(request):
        raise httpx.ReadTimeout("secret response must never be logged")

    # Restore the original class before installing a second transport.
    monkeypatch.undo()
    mock_model(monkeypatch, timeout)
    result = run(
        "优化器",
        mode="llm",
        execute=True,
        terms=["优化器"],
        db_path=library,
        env_file=config,
    )
    assert result["status"] == "model_error" and result["evidence"]["count"] == 2
    assert (
        result["metering"]["calls"] == 1
        and result["metering"]["unknown_usage_calls"] == 1
    )
    assert "secret response" not in json.dumps(result)


def test_invalid_quote_does_not_become_an_answer(library, tmp_path, monkeypatch):
    mock_model(
        monkeypatch,
        lambda req: response({"findings": [finding(quote="imagined quote")]}),
    )
    result = run(
        "优化器",
        mode="llm",
        execute=True,
        terms=["优化器"],
        db_path=library,
        env_file=configure(tmp_path),
    )
    assert result["status"] == "insufficient_evidence" and not result["findings"]
    assert result["rejected_findings"] == 1
    assert len(result["validation_attempts"]) == 2
    assert result["metering"]["calls"] == 2


def test_failed_answer_repaired_once_and_original_preserved(
    library, tmp_path, monkeypatch
):
    calls = []

    def respond(request):
        calls.append(json.loads(request.content))
        return response(
            {"findings": [finding(quote="rewritten") if len(calls) == 1 else finding()]}
        )

    mock_model(monkeypatch, respond)
    result = run(
        "SQL",
        mode="llm",
        execute=True,
        terms=["SQL"],
        db_path=library,
        env_file=configure(tmp_path),
    )
    assert result["status"] == "answered"
    assert result["initial_rejected_findings"] == 1 and result["rejected_findings"] == 0
    assert (
        result["validation_attempts"][0]["answer"]["findings"][0]["evidence"][0][
            "quote"
        ]
        == "rewritten"
    )
    repair = json.loads(calls[1]["messages"][1]["content"])
    assert repair["validation"]["issues"][0]["code"] == "quote_not_literal_in_read_page"
    assert len(calls) == 2 and result["findings"][0]["evidence"][0]["version_sha256"]


def test_review_index_requires_acceptance_and_supports_revoke(
    library, tmp_path, monkeypatch
):
    from application.retrieval import retrieve_context

    mock_model(monkeypatch, lambda req: response({"findings": [finding()]}))
    out = tmp_path / "knowledge"
    result = run(
        "SQL",
        mode="llm",
        execute=True,
        terms=["SQL"],
        db_path=library,
        output=out,
        env_file=configure(tmp_path),
    )
    before = library.read_bytes(), Path(result["result_path"]).read_bytes()
    assert not retrieve_context("SQL", db_path=library)["reviewed_knowledge"]
    feedback(result["run_id"], "needs_more", output=out)
    assert not retrieve_context("SQL", db_path=library)["reviewed_knowledge"]
    feedback(result["run_id"], "accepted", output=out)
    context = retrieve_context("SQL", db_path=library, max_chars=2000)
    assert len(context["reviewed_knowledge"]) == 1
    assert context["evidence_chars"] <= 2000
    assert context["reviewed_knowledge"][0]["finding"]["evidence"][0]["version_sha256"]
    assert not retrieve_context("SQL", db_path=library, source="notion")[
        "reviewed_knowledge"
    ]
    assert not retrieve_context("SQL", db_path=library, since_days=1)[
        "reviewed_knowledge"
    ]
    feedback(result["run_id"], "revoked", output=out)
    assert not retrieve_context("SQL", db_path=library)["reviewed_knowledge"]
    assert before == (library.read_bytes(), Path(result["result_path"]).read_bytes())


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE items SET body=body || ' changed' WHERE item_id='u'",
        "UPDATE items SET tombstone=1 WHERE item_id='u'",
        "UPDATE item_details SET provenance_json=json_set(provenance_json,'$.author_role','assistant') WHERE item_id='u'",
    ],
)
def test_changed_deleted_or_role_changed_source_expires_review(
    library, tmp_path, monkeypatch, change
):
    import sqlite3

    from application.retrieval import retrieve_context

    mock_model(monkeypatch, lambda req: response({"findings": [finding()]}))
    result = run(
        "SQL",
        mode="llm",
        execute=True,
        terms=["SQL"],
        db_path=library,
        env_file=configure(tmp_path),
    )
    out = library.parent / "knowledge"
    feedback(result["run_id"], "accepted", output=out)
    assert retrieve_context("SQL", db_path=library)["reviewed_knowledge"]
    with sqlite3.connect(library) as conn:
        # Even an edit outside the literal quote invalidates its version binding.
        conn.execute(change)
    assert not retrieve_context("SQL", db_path=library)["reviewed_knowledge"]
    with pytest.raises(ValueError, match="sources changed"):
        feedback(result["run_id"], "accepted", output=out)


def test_mcp_validation_ticket_limits_repairs_and_rejects_stale_pages(library):
    import sqlite3

    from application.validation import AnswerValidation
    from lake.query import read_entry

    validator = AnswerValidation()
    validator.remember(read_entry("u", db_path=library))
    bad = {"findings": [finding(quote="invented")]}
    first = validator.validate("one", bad, db_path=library)
    assert first["repair_allowed"] and first["attempts"] == 1
    bypass = validator.validate("one", bad, db_path=library)
    assert bypass["status"] == "validation_id_required"
    second = validator.validate(
        "one",
        {"findings": [finding()]},
        db_path=library,
        validation_id=first["validation_id"],
    )
    assert second["valid"] and not second["repair_allowed"]
    assert (
        validator.validate(
            "one", bad, db_path=library, validation_id=first["validation_id"]
        )["status"]
        == "validation_closed"
    )
    with sqlite3.connect(library) as conn:
        conn.execute("UPDATE items SET tombstone=1 WHERE item_id='u'")
    stale = validator.validate("two", {"findings": [finding()]}, db_path=library)
    assert stale["issues"][0]["code"] == "source_not_read"


def test_validator_checks_all_findings_and_malformed_fields():
    from analysis.validation import check_answer

    excerpts = [
        {"item_id": "u", "role": "user", "text": "请解释优化器如何处理 SQL 聚合。"}
    ]
    too_many = check_answer({"findings": [finding()] * 13}, excerpts)
    assert not too_many["findings"] and too_many["rejected"] == 13
    malformed = finding()
    malformed["category"] = []
    malformed["basis"] = []
    invalid = check_answer({"findings": [malformed]}, excerpts)
    assert {i["code"] for i in invalid["issues"]} >= {
        "invalid_category",
        "invalid_basis",
    }
    wrong_role = check_answer(
        {"findings": [finding(role="assistant_suggestion")]}, excerpts
    )
    assert wrong_role["issues"][0]["code"] == "basis_role_mismatch"


def test_mcp_second_failure_is_partial_not_validated(library):
    from application.validation import AnswerValidation
    from lake.query import read_entry

    validator = AnswerValidation()
    validator.remember(read_entry("u", db_path=library))
    answer = {"findings": [finding(), finding(quote="invalid")]}
    first = validator.validate("partial", answer, db_path=library)
    final = validator.validate(
        "partial", answer, db_path=library, validation_id=first["validation_id"]
    )
    assert final["status"] == "partial" and not final["valid"]
    assert len(final["findings"]) == 1 and not final["repair_allowed"]


def test_external_agent_candidate_joins_same_review_and_retrieval_loop(library):
    from application.retrieval import retrieve_context
    from application.validation import AnswerValidation
    from lake.query import read_entry

    validator = AnswerValidation()
    validator.remember(read_entry("u", db_path=library))
    payload = {"findings": [finding()], "gaps": ["待补充另一阶段资料"]}
    result = validator.validate("external", payload, db_path=library)
    # Mutating caller-owned data after validation cannot alter the submitted result.
    payload["findings"][0]["statement"] = "unvalidated replacement"
    before = library.read_bytes()
    candidate = validator.submit(
        "external", result["validation_id"], "SQL", db_path=library
    )
    saved_path = Path(candidate["result_path"])
    saved = json.loads(saved_path.read_text())
    assert saved["review_state"] == "unreviewed" and saved["mode"] == "external_agent"
    assert saved["findings"][0]["statement"] == "用户曾询问 SQL 聚合优化。"
    assert saved["gaps"] == ["待补充另一阶段资料"]
    assert saved["metering"] == {
        "server_model_calls": 0,
        "external_agent_usage": "not_reported",
    }
    assert saved_path.stat().st_mode & 0o777 == 0o600
    original_run = saved_path.read_bytes()
    assert not retrieve_context("SQL", db_path=library)["reviewed_knowledge"]
    assert (
        validator.submit("external", result["validation_id"], "SQL", db_path=library)
        == candidate
    )
    assert len(list(saved_path.parent.glob("*.json"))) == 1
    feedback(candidate["run_id"], "accepted", output=library.parent / "knowledge")
    assert retrieve_context("SQL", db_path=library)["reviewed_knowledge"]
    feedback(candidate["run_id"], "revoked", output=library.parent / "knowledge")
    assert not retrieve_context("SQL", db_path=library)["reviewed_knowledge"]
    assert before == library.read_bytes() and original_run == saved_path.read_bytes()


def test_submission_rejects_open_foreign_or_stale_ticket(library):
    import sqlite3

    from application.validation import AnswerValidation
    from lake.query import read_entry

    validator = AnswerValidation()
    validator.remember(read_entry("u", db_path=library))
    first = validator.validate(
        "open", {"findings": [finding(quote="invalid")]}, db_path=library
    )
    with pytest.raises(ValueError, match="closed validation"):
        validator.submit("open", first["validation_id"], "SQL", db_path=library)
    valid = validator.validate("valid", {"findings": [finding()]}, db_path=library)
    with pytest.raises(ValueError, match="closed validation"):
        validator.submit("valid", first["validation_id"], "SQL", db_path=library)
    with sqlite3.connect(library) as conn:
        conn.execute("UPDATE items SET body=body || ' newer' WHERE item_id='u'")
    with pytest.raises(ValueError, match="source changed"):
        validator.submit("valid", valid["validation_id"], "SQL", db_path=library)
    assert not (library.parent / "knowledge/runs").exists()


def test_submission_preserves_partial_failure_without_acceptance(library):
    from application.validation import AnswerValidation
    from lake.query import read_entry

    validator = AnswerValidation()
    validator.remember(read_entry("u", db_path=library))
    payload = {"findings": [finding(), finding(quote="invalid")]}
    first = validator.validate("partial", payload, db_path=library)
    validator.validate(
        "partial", payload, validation_id=first["validation_id"], db_path=library
    )
    candidate = validator.submit(
        "partial", first["validation_id"], "SQL", db_path=library
    )
    saved = json.loads(Path(candidate["result_path"]).read_text())
    assert saved["status"] == "partial" and saved["rejected_findings"] == 1
    assert (
        len(saved["validation_attempts"]) == 2 and saved["review_state"] == "unreviewed"
    )
    assert not (library.parent / "knowledge/index.sqlite3").exists()
    with pytest.raises(ValueError, match="question differs"):
        validator.submit(
            "partial", first["validation_id"], "different", db_path=library
        )


def test_distant_quotes_from_same_source_remain_readable_after_review(library):
    import sqlite3

    from application.retrieval import retrieve_context
    from application.validation import AnswerValidation
    from lake.query import read_entry

    first, second = "SQL 首段明确表达。", "SQL 末段另一项限定。"
    body = "prefix " * 30 + first + " filler " * 400 + second + " suffix" * 30
    with sqlite3.connect(library) as conn:
        conn.execute("UPDATE items SET body=? WHERE item_id='u'", (body,))
    validator = AnswerValidation()
    for quote in (first, second):
        validator.remember(
            read_entry(
                "u", offset=body.index(quote) - 150, max_chars=400, db_path=library
            )
        )
    value = finding(quote=first)
    value["evidence"].append({"item_id": "u", "quote": second})
    result = validator.validate("long", {"findings": [value]}, db_path=library)
    candidate = validator.submit(
        "long", result["validation_id"], "SQL", db_path=library
    )
    saved = json.loads(Path(candidate["result_path"]).read_text())
    for item in saved["evidence"]["items"]:
        reread = read_entry(
            "u", offset=item["offset"], max_chars=len(item["text"]), db_path=library
        )
        assert reread["text"] == item["text"]
    feedback(candidate["run_id"], "accepted", output=library.parent / "knowledge")
    bundle = retrieve_context("SQL", db_path=library)
    assert bundle["reviewed_knowledge"] and bundle["evidence_chars"] <= 14000
    for quote in (first, second):
        assert any(quote in item["text"] for item in bundle["items"])
    # A one-page budget cannot represent both distant citations: skip the knowledge.
    assert not retrieve_context("SQL", db_path=library, limit=1)["reviewed_knowledge"]


def test_whitespace_cannot_bypass_citation_or_statement_length_bounds():
    from analysis.validation import check_answer

    text = " " * 251 + "fact"
    value = finding(quote=text)
    result = check_answer(
        {"findings": [value]}, [{"item_id": "u", "text": text, "role": "user"}]
    )
    assert not result["valid"] and result["issues"][0]["code"] == "invalid_quote"
    value = finding(quote="fact")
    value["statement"] = " " * 1501 + "statement"
    result = check_answer(
        {"findings": [value]}, [{"item_id": "u", "text": text, "role": "user"}]
    )
    assert not result["valid"] and result["issues"][0]["code"] == "invalid_statement"


def test_review_one_finding_without_accepting_or_revoking_other_findings(library):
    from application.retrieval import retrieve_context
    from application.validation import AnswerValidation
    from lake.query import read_entry

    validator = AnswerValidation()
    for key in ("u", "a"):
        validator.remember(read_entry(key, db_path=library))
    second = finding(
        role="assistant_suggestion", key="a", quote="建议对优化器进行分组聚合改写评估。"
    )
    second["statement"] = "SQL 方面的历史助手建议。"
    validated = validator.validate(
        "selective", {"findings": [finding(), second]}, db_path=library
    )
    candidate = validator.submit(
        "selective", validated["validation_id"], "SQL", db_path=library
    )
    out = library.parent / "knowledge"
    original = Path(candidate["result_path"]).read_bytes()

    def keys():
        return {
            n["knowledge_id"]
            for n in retrieve_context("SQL", db_path=library)["reviewed_knowledge"]
        }

    feedback(candidate["run_id"], "accepted", output=out, finding_numbers=[1])
    assert keys() == {candidate["run_id"] + ":0"}
    feedback(candidate["run_id"], "accepted", output=out, finding_numbers=[2])
    assert keys() == {candidate["run_id"] + ":0", candidate["run_id"] + ":1"}
    feedback(candidate["run_id"], "revoked", output=out, finding_numbers=[1])
    assert keys() == {candidate["run_id"] + ":1"}
    feedback(candidate["run_id"], "rejected", output=out)
    assert not keys() and original == Path(candidate["result_path"]).read_bytes()
    for invalid in ([], [0], [3], [True], [1, 1]):
        with pytest.raises(ValueError, match="finding_numbers"):
            feedback(
                candidate["run_id"], "accepted", output=out, finding_numbers=invalid
            )


def test_repair_failure_preserves_initial_valid_findings_and_usage(
    library, tmp_path, monkeypatch
):
    calls = []

    def respond(request):
        calls.append(request)
        if len(calls) > 1:
            raise httpx.ReadTimeout("private")
        return response({"findings": [finding(), finding(quote="invalid")]})

    mock_model(monkeypatch, respond)
    result = run(
        "SQL",
        mode="llm",
        execute=True,
        terms=["SQL"],
        db_path=library,
        env_file=configure(tmp_path),
    )
    assert result["status"] == "partial" and len(result["findings"]) == 1
    assert result["repair_error"]["type"] == "RuntimeError"
    assert (
        result["metering"]["calls"] == 2
        and result["metering"]["unknown_usage_calls"] == 1
    )


def test_fixed_eval_does_not_invent_labels_or_overwrite(library, tmp_path):
    from scripts.eval_knowledge import evaluate

    questions = tmp_path / "questions.json"
    questions.write_text(
        json.dumps(
            {
                "questions": [
                    {
                        "id": "roles",
                        "question": "优化器",
                        "terms": ["优化器"],
                        "target_roles": ["user", "assistant"],
                    },
                    {
                        "id": "empty",
                        "question": "MISSING",
                        "terms": ["MISSING"],
                        "target_roles": [],
                        "expect_empty": True,
                    },
                ]
            }
        )
    )
    out = tmp_path / "evaluation"
    before = library.read_bytes()
    result = evaluate(library, questions, out)
    assert result["model_calls"] == 0 and result["source_db_unchanged"]
    assert (
        result["target_role_cases"] == 1 and result["target_role_coverage_cases"] == 1
    )
    assert (
        result["statement_accuracy"] is None and result["relevance_precision"] is None
    )
    review = json.loads((out / "review-template.json").read_text())
    assert review["reviews"][0]["candidate_relevance"][0]["relevant"] is None
    assert before == library.read_bytes()
    with pytest.raises(FileExistsError):
        evaluate(library, questions, out)
