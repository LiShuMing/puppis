"""Replay a saved bad agent answer through real MCP, entirely offline.

The replay client drops invalid findings once. This does not claim an LLM repair.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from analysis.artifacts import write_json
from scripts.eval_knowledge import file_hash


async def replay(db: Path, previous: Path, output: Path):
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    if (previous / "answer.json").stat().st_size > 65536 or (
        previous / "mcp-audit.jsonl"
    ).stat().st_size > 4 * 1024 * 1024:
        raise ValueError("old run exceeds replay input bound")
    text = json.loads((previous / "answer.json").read_text())["text"]
    payload = json.loads(text[text.index("{") : text.rindex("}") + 1])
    calls = [
        json.loads(line)
        for line in (previous / "mcp-audit.jsonl").read_text().splitlines()
    ]
    before = file_hash(db)
    old_answer_hash = file_hash(previous / "answer.json")
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "serve.mcp_server"],
        cwd=str(ROOT),
        env={
            **os.environ,
            "EVIDPLANE_DB": str(db.resolve()),
            "EVIDPLANE_MCP_PROFILE": "readonly",
            "EVIDPLANE_AUDIT_PATH": str(output / "mcp-audit.jsonl"),
        },
    )
    async with (
        asyncio.timeout(30),
        stdio_client(params) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        for call in calls:
            if call["tool"] == "get":
                result = await session.call_tool("get", call["arguments"])
                assert not result.is_error
        first = await session.call_tool(
            "validate_answer", {"task_id": "replay", "answer": payload}
        )
        first = json.loads(first.content[0].text)
        assert first["status"] == "repair_required" and first["rejected"] > 0
        second = await session.call_tool(
            "validate_answer",
            {
                "task_id": "replay",
                "validation_id": first["validation_id"],
                "answer": {
                    "findings": first["findings"],
                    "gaps": [
                        "Unverified findings removed; evidence insufficient for those claims."
                    ],
                },
            },
        )
        second = json.loads(second.content[0].text)
        third = await session.call_tool(
            "validate_answer",
            {
                "task_id": "replay",
                "validation_id": first["validation_id"],
                "answer": payload,
            },
        )
        third = json.loads(third.content[0].text)
        assert third["status"] == "validation_closed"
    result = {
        "mode": "offline_saved_answer_replay",
        "model_calls": 0,
        "first_rejected": first["rejected"],
        "issues": first["issues"],
        "remaining_valid_findings": len(second["findings"]),
        "dropped_insufficient": first["rejected"],
        "repair_method": "replay_client_dropped_invalid_findings; not_an_agent_model_repair",
        "third_attempt_status": third["status"],
        "source_db_unchanged": before == file_hash(db),
        "old_answer_unchanged": old_answer_hash == file_hash(previous / "answer.json"),
        "passed": second["valid"] and third["status"] == "validation_closed",
    }
    write_json(output / "result.json", result)
    print(json.dumps(result, ensure_ascii=False))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--previous", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    raise SystemExit(
        0 if asyncio.run(replay(args.db, args.previous, args.output))["passed"] else 1
    )
