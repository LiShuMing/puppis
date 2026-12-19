"""Synthetic evidence for branch selection, immutable history and cited analysis."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from norma.security import Redactor

from analysis.chatgpt import (
    LLMConfig,
    ModelClient,
    load_config,
    prepare_chunks,
    run_pilot,
    validate_findings,
)
from connectors.chatgpt import ChatGPTExportConnector
from lake.db import connect
from lake.ingest import ingest_pull_records
from lake.query import get, search
from lake.versioned_raw_store import VersionedLocalRawStore


def message(mid, role, text, *, content_type="text"):
    return {
        "id": mid,
        "create_time": 1700000000,
        "author": {"role": role},
        "content": {"content_type": content_type, "parts": [text]},
        "metadata": {},
    }


def conversation(cid="c1"):
    return {
        "id": cid,
        "title": "Synthetic project",
        "create_time": 1700000000,
        "current_node": "answer",
        "mapping": {
            "root": {"parent": None, "message": None},
            "user": {
                "parent": "root",
                "message": message("u1", "user", "I prefer small reviewable changes."),
            },
            "old": {
                "parent": "user",
                "message": message("old", "assistant", "Wrong alternative"),
            },
            "thought": {
                "parent": "user",
                "message": message(
                    "t1", "assistant", "Hidden reasoning", content_type="thoughts"
                ),
            },
            "answer": {
                "parent": "thought",
                "message": message("a1", "assistant", "Consider immutable objects."),
            },
        },
    }


def export(tmp_path, convs=None):
    path = tmp_path / "export.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(
            "export_manifest.json",
            json.dumps(
                {
                    "logical_files": {
                        "conversations.json": {"files": ["conversations-000.json"]}
                    }
                }
            ),
        )
        z.writestr("conversations-000.json", json.dumps(convs or [conversation()]))
        z.writestr("private-attachment.dat", b"not opened")
    return path


def test_current_branch_and_nonvisible_exclusion(tmp_path):
    broken = conversation("broken")
    broken["current_node"] = None
    connector = ChatGPTExportConnector(export(tmp_path, [conversation(), broken]))
    records = connector.pull()
    assert [r.provenance["message_id"] for r in records] == ["u1", "a1"]
    assert [r.provenance["source"] for r in records] == ["platform", "agent"]
    assert connector.stats["excluded_conversations"] == 1
    assert connector.issues[0]["reason"] == "missing_current_branch"
    cutoff = datetime(2025, 1, 1, tzinfo=UTC)
    assert connector.pull(cutoff) == []


def test_duplicate_conversation_rejected(tmp_path):
    connector = ChatGPTExportConnector(
        export(tmp_path, [conversation(), conversation()])
    )
    with pytest.raises(ValueError, match="duplicate"):
        connector.pull()


def test_immutable_versions_and_full_provenance(tmp_path):
    records = ChatGPTExportConnector(export(tmp_path)).pull()
    db = tmp_path / "lake.db"
    store = VersionedLocalRawStore(tmp_path / "raw")
    first = ingest_pull_records(records, raw_store=store, db_path=db)
    again = ingest_pull_records(records, raw_store=store, db_path=db)
    assert first["inserted"] == again["unchanged"] == 2
    old = records[0]
    changed = dataclasses.replace(
        old, raw={**old.raw, "revision": 2}, text=old.text + " Updated."
    )
    ingest_pull_records([changed], raw_store=store, db_path=db)
    conn = connect(db)
    try:
        versions = conn.execute(
            "SELECT content_hash, uri FROM raw_objects WHERE item_id=?", (old.item_id,)
        ).fetchall()
        assert len(versions) == 2
        for version in versions:
            assert (
                hashlib.sha256(
                    Path(version["uri"].removeprefix("file://")).read_bytes()
                ).hexdigest()
                == version["content_hash"]
            )
    finally:
        conn.close()
    user = get(old.item_id, db_path=str(db))
    assistant = get(records[1].item_id, db_path=str(db))
    assert user["provenance"]["author_role"] == "user"
    assert assistant["provenance"]["author_role"] == "assistant"
    assert assistant["trust_level"] < user["trust_level"]
    assert (
        search(q="reviewable", source="chatgpt_export", db_path=str(db))["count"] == 1
    )


def test_content_address_corruption_is_detected(tmp_path):
    store = VersionedLocalRawStore(tmp_path)
    when = datetime(2026, 1, 1, tzinfo=UTC)
    _, uri = store.write("../../source", "../../item", {"v": 1}, when=when)
    path = Path(uri.removeprefix("file://"))
    assert path.is_relative_to(tmp_path)
    path.write_text("broken")
    with pytest.raises(ValueError, match="corrupt"):
        store.write("../../source", "../../item", {"v": 1}, when=when)


def test_role_and_exact_quote_are_enforced():
    excerpts = [
        {"item_id": "u", "role": "user", "text": "Prefer small changes."},
        {"item_id": "a", "role": "assistant", "text": "Use a large rewrite."},
    ]
    good = {
        "category": "明确偏好",
        "statement": "用户明确表达偏好小改动。",
        "basis": "user_explicit",
        "confidence": "high",
        "evidence": [{"item_id": "u", "quote": "small changes"}],
    }
    bad_role = {**good, "evidence": [{"item_id": "a", "quote": "large rewrite"}]}
    fabricated = {**good, "evidence": [{"item_id": "u", "quote": "Never use Python"}]}
    accepted, rejected = validate_findings(
        {"findings": [good, bad_role, fabricated]}, excerpts
    )
    assert accepted == [good]
    assert rejected == 2


def test_config_is_not_shell_and_secrets_are_redacted(tmp_path, monkeypatch):
    for name in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "LLM_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    config_path = tmp_path / "env"
    config_path.write_text(
        "LLM_BASE_URL='https://example.invalid/v1'\nLLM_API_KEY='$(touch SENTINEL)'\nLLM_MODEL=pilot\nLLM_TIMEOUT=30 # comment\n"
    )
    config = load_config(config_path)
    assert config.api_key == "$(touch SENTINEL)"
    assert config.api_key not in repr(config)
    assert not (tmp_path / "SENTINEL").exists()
    redactor = Redactor()
    assert (
        redactor.redact_text(
            "key: " + config.api_key,
            extra_secrets=(config.api_key,),
            replacement="[REDACTED_SECRET]",
        )
        == "key: [REDACTED_SECRET]"
    )
    assert "sk-abcdefghijklmnop" not in redactor.redact_text("sk-abcdefghijklmnop")


def test_long_conversation_coverage_is_explicit():
    conv = {
        "conversation_id": "x",
        "title": "Long",
        "first_at": "2026-01-01",
        "text_chars": 40000,
        "messages": [
            {"item_id": str(i), "role": "user", "at": "2026-01-01", "text": "x" * 4000}
            for i in range(10)
        ],
    }
    chunks, coverage = prepare_chunks(conv, "")
    assert len(chunks) == 2
    assert coverage["partial"] is True
    assert coverage["selected_messages"] < coverage["total_messages"]


def test_mocked_model_cache_and_request_budget(tmp_path, monkeypatch):
    config = LLMConfig("https://example.aliyuncs.com/v1", "test-key", "test-model")
    excerpt = {"item_id": "u", "role": "user", "text": "Small changes."}
    finding = {
        "category": "明确偏好",
        "statement": "小改动",
        "basis": "user_explicit",
        "confidence": "high",
        "evidence": [{"item_id": "u", "quote": "Small changes"}],
    }
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"findings": [finding]})},
                    }
                ],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 30,
                    "total_tokens": 130,
                },
            },
        )

    original = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs),
    )
    client = ModelClient(config, tmp_path, max_calls=1, max_input_chars=10000)
    assert client.extract({"messages": [excerpt]}, [excerpt])["findings"] == [finding]
    assert client.extract({"messages": [excerpt]}, [excerpt])["findings"] == [finding]
    assert client.cache_hits == 1 and len(calls) == 1
    assert json.loads(calls[0].content)["enable_thinking"] is False
    with pytest.raises(RuntimeError, match="budget"):
        client.extract({"different": True}, [excerpt])


def test_pilot_local_report_with_mocked_endpoint(tmp_path, monkeypatch):
    db = tmp_path / "pilot.db"
    records = ChatGPTExportConnector(
        export(tmp_path, [conversation("c1"), conversation("c2")])
    ).pull()
    ingest_pull_records(
        records, raw_store=VersionedLocalRawStore(tmp_path / "raw"), db_path=db
    )
    config = LLMConfig("https://example.invalid/v1", "test-key", "test-model")
    original = httpx.Client

    def respond(request):
        body = json.loads(request.content)
        payload = json.loads(body["messages"][1]["content"])
        if "messages" in payload:
            user = next(m for m in payload["messages"] if m["role"] == "user")
            findings = [
                {
                    "category": "明确偏好",
                    "statement": "历史用户偏好小改动。",
                    "basis": "user_explicit",
                    "confidence": "high",
                    "evidence": [
                        {
                            "item_id": user["item_id"],
                            "quote": "small reviewable changes",
                        }
                    ],
                }
            ]
        else:
            findings = payload["findings"][:1]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"findings": findings})},
                    }
                ]
            },
        )

    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs),
    )
    output = tmp_path / "analysis"
    result = run_pilot(db, output, config, count=2, execute=True)
    assert result["status"] == "complete"
    assert result["calls"] == 3
    assert (output / "report.md").is_file() and (output / "synthesis.md").is_file()
    resumed = run_pilot(db, output, config, count=2, execute=True)
    assert resumed["calls"] == 0 and resumed["cache_hits"] == 3
    persisted = json.loads((output / "results.json").read_text())
    assert persisted["cumulative_calls"] == 3
    assert persisted["cumulative_usage_unknown_calls"] == 0


def test_timeout_preserves_success_and_marks_unknown_usage(tmp_path, monkeypatch):
    db = tmp_path / "pilot.db"
    records = ChatGPTExportConnector(
        export(tmp_path, [conversation("c1"), conversation("c2")])
    ).pull()
    ingest_pull_records(
        records, raw_store=VersionedLocalRawStore(tmp_path / "raw"), db_path=db
    )
    config = LLMConfig("https://example.invalid/v1", "test-key", "test-model")
    original = httpx.Client
    requests = []
    fail = [True]

    def respond(request):
        payload = json.loads(json.loads(request.content)["messages"][1]["content"])
        requests.append(payload)
        if fail[0] and len(requests) == 2:
            raise httpx.ReadTimeout("simulated timeout")
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": '{"findings":[]}'}}
                ]
            },
        )

    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs),
    )
    output = tmp_path / "analysis"
    partial = run_pilot(db, output, config, count=2, execute=True)
    assert partial["status"] == "partial" and partial["completed_chunks"] == 1
    assert (output / "report.md").is_file()
    fail[0] = False
    complete = run_pilot(db, output, config, count=2, execute=True)
    assert complete["status"] == "complete" and complete["cache_hits"] == 1
    assert len(requests) == 3
    state = json.loads((output / "results.json").read_text())
    assert state["cumulative_calls"] == 3
    assert state["cumulative_usage_unknown_calls"] == 1
