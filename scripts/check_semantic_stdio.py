"""Actual offline-vector MCP retrieval/readback on the frozen synthetic suite."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]


async def check(args: argparse.Namespace) -> None:
    """Verify local model orchestration through actual stdio without source writes."""
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    before = hashlib.sha256(args.db.read_bytes()).hexdigest()
    audit = args.output / "audit.jsonl"
    env = dict(
        os.environ,
        EVIDPLANE_DB=str(args.db.resolve()),
        EVIDPLANE_MCP_PROFILE="readonly",
        EVIDPLANE_DEMO_SEED="0",
        EVIDPLANE_AUDIT_PATH=str(audit.resolve()),
        EVIDPLANE_SEMANTIC="1",
        EVIDPLANE_MODEL_DIR=str(args.model_dir.resolve()),
        EVIDPLANE_VECTOR_INDEX=str(args.index.resolve()),
        EVIDPLANE_EMBEDDING_PYTHON=str(args.encoder_python.absolute()),
        EVIDPLANE_MIN_VECTOR_SCORE="0.55",
        EVIDPLANE_RERANK="1",
        EVIDPLANE_DEDUPLICATE="1",
        EVIDPLANE_RETRIEVAL_EVENTS=str((args.output / "events.jsonl").resolve()),
        EVIDPLANE_SHADOW="lexical",
    )
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "application.mcp_server"], cwd=str(ROOT), env=env
    )
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer) as session,
    ):
        await session.initialize()

        async def call(name: str, arguments: dict) -> dict:
            reply = await session.call_tool(name, arguments)
            assert not reply.is_error
            return json.loads(reply.content[0].text)

        result = await call("retrieve", {"question": "怎样减少重复式的盘片操作"})
        assert [item["item_id"] for item in result["items"]] == ["cache"]
        assert result["retrieval"] == "lexical_with_local_vector_fallback_v1"
        assert result["retrieval_event"]["shadow"]["selected_ids_sha256"] == []
        page = await call("get", {"item_id": "cache"})
        quote = "缓存命中后可以避免反复读取磁盘。"
        assert quote in page["text"]
        valid = await call(
            "validate_answer",
            {
                "task_id": "semantic-probe",
                "answer": {
                    "findings": [
                        {
                            "category": "知识主题",
                            "statement": "历史资料说明缓存可减少磁盘读取。",
                            "basis": "assistant_suggestion"
                            if page["provenance"]["author_role"] == "assistant"
                            else "user_explicit",
                            "confidence": "high",
                            "evidence": [{"item_id": "cache", "quote": quote}],
                        }
                    ]
                },
            },
        )
        assert valid["status"] == "validated"
    assert hashlib.sha256(args.db.read_bytes()).hexdigest() == before
    for event in map(json.loads, audit.read_text().splitlines()):
        proc = Path(f"/proc/{event['server_pid']}/stat")
        assert (
            not proc.exists()
            or proc.read_text().rpartition(")")[2].split()[19]
            != event["server_start_ticks"]
        )
    (args.output / "result.json").write_text(
        json.dumps(
            {
                "passed": True,
                "offline_vector_mcp": True,
                "external_model_calls": 0,
                "source_unchanged": True,
                "owned_server_exited": True,
                "pi_opencode_run": False,
            },
            indent=2,
        )
        + "\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("db", "index", "model-dir", "encoder-python", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(asyncio.wait_for(check(args), timeout=120))


if __name__ == "__main__":
    main()
