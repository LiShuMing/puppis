#!/usr/bin/env python3
"""Real stdio SDK acceptance on synthetic evidence; does not run pi/OpenCode."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from connectors.base import PullRecord
from lake import chunk_index
from lake.ingest import ingest_pull_records
from lake.raw_store import LocalRawStore

ROOT = Path(__file__).resolve().parents[1]
QUOTE = "Keep evidence linked to its original source."


async def probe(root: Path, profile: str) -> dict:
    """Check a fresh server's tool boundaries, source readback and quote gate."""
    audit = root / f"{profile}.jsonl"
    db = root / "lake.db"
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    env = dict(
        os.environ,
        EVIDPLANE_DB=str(db),
        EVIDPLANE_RAW_ROOT=str(root / "raw"),
        EVIDPLANE_RAW_BACKEND="local",
        EVIDPLANE_DEMO_SEED="0",
        EVIDPLANE_MCP_PROFILE=profile,
        EVIDPLANE_AUDIT_PATH=str(audit),
    )
    for name in (
        "EVIDPLANE_SEMANTIC",
        "EVIDPLANE_MODEL_DIR",
        "EVIDPLANE_VECTOR_INDEX",
        "EVIDPLANE_EMBEDDING_PYTHON",
        "EVIDPLANE_MIN_VECTOR_SCORE",
        "EVIDPLANE_RERANK",
        "EVIDPLANE_DEDUPLICATE",
        "EVIDPLANE_RETRIEVAL_EVENTS",
        "EVIDPLANE_SHADOW",
    ):
        env.pop(name, None)
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "application.mcp_server"], cwd=str(ROOT), env=env
    )
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer) as session,
    ):
        await session.initialize()
        names = {tool.name for tool in (await session.list_tools()).tools}
        basic = {"retrieve", "get", "validate_answer"}
        if profile == "readonly":
            assert names == basic
        elif profile == "agent":
            assert names == basic | {"submit_answer"}
        else:
            assert basic | {"search", "pack", "list_connectors"} <= names

        async def call(name: str, arguments: dict) -> dict:
            result = await session.call_tool(name, arguments)
            assert not result.is_error, f"stdio tool failed: {name}"
            return json.loads(result.content[0].text)

        found = await call("retrieve", {"question": "evidence"})
        assert found["items"][0]["item_id"] == "synthetic-user"
        assert found["items"][0]["matched_chunk"]["chunk_id"]
        page = await call("get", {"item_id": "synthetic-user"})
        assert QUOTE in page["text"]
        answer = {
            "findings": [
                {
                    "statement": QUOTE,
                    "basis": "user_explicit",
                    "confidence": "high",
                    "category": "知识主题",
                    "evidence": [{"item_id": "synthetic-user", "quote": QUOTE}],
                }
            ]
        }
        valid = await call("validate_answer", {"task_id": profile, "answer": answer})
        assert valid["status"] == "validated"
        if profile == "full":
            states = await call("list_connectors", {})
            assert states["connectors"][0]["connector_id"] == "notion"
            assert (await call("search", {"q": "evidence"}))["count"] == 1
            assert (await call("pack", {"budget_tokens": 0}))["token_estimate"] == 0
        if profile == "agent":
            saved = await call(
                "submit_answer",
                {
                    "task_id": profile,
                    "validation_id": valid["validation_id"],
                    "question": "How to keep evidence?",
                },
            )
            assert Path(saved["result_path"]).is_file()
    for event in map(json.loads, audit.read_text().splitlines()):
        stat = Path(f"/proc/{event['server_pid']}/stat")
        if stat.exists():
            assert (
                stat.read_text().rpartition(")")[2].split()[19]
                != event["server_start_ticks"]
            )
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    return {
        "profile": profile,
        "tools": sorted(names),
        "database_unchanged": True,
        "owned_server_exited": True,
        "model_calls": 0,
        "pi_opencode_run": False,
    }


async def run(root: Path) -> None:
    """Use one isolated source and fresh MCP processes for three profiles."""
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    row = PullRecord(
        item_id="synthetic-user",
        connector_id="notion",
        kind="page",
        title="Evidence recovery",
        url="https://example.test/source",
        captured_at=datetime.now(UTC).isoformat(),
        text=QUOTE,
        raw={"text": QUOTE},
        provenance={"source": "platform", "author_role": "user"},
    )
    ingest_pull_records(
        [row], db_path=root / "lake.db", raw_store=LocalRawStore(root / "raw")
    )
    chunk_index.rebuild(root / "lake.db")
    results = []
    for profile in ("full", "readonly", "agent"):
        async with asyncio.timeout(30):
            results.append(await probe(root, profile))
    (root / "result.json").write_text(json.dumps(results, indent=2) + "\n")
    print(json.dumps(results), flush=True)


def main() -> int:
    """Require a new output directory so previous evidence is never overwritten."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True, type=Path)
    args = parser.parse_args()
    asyncio.run(run(args.work_dir.resolve()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
