"""Real stdio client check. Use an isolated fixture DB via EVIDPLANE_DB."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]


async def check():
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "application.mcp_server"],
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        cwd=str(ROOT),
    )
    async with (
        asyncio.timeout(25),
        stdio_client(params) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        names = {t.name for t in (await session.list_tools()).tools}
        profile = os.environ.get("EVIDPLANE_MCP_PROFILE", "full")
        if profile in {"readonly", "agent"}:
            assert names == {"retrieve", "get", "validate_answer"} | (
                {"submit_answer"} if profile == "agent" else set()
            )
        else:
            assert {"retrieve", "ask", "feedback"} <= names
        response = await session.call_tool("retrieve", {"question": "pack", "limit": 3})
        assert not response.is_error
        evidence = json.loads(response.content[0].text)
        assert evidence["count"] > 0
        if profile in {"readonly", "agent"}:
            response = await session.call_tool(
                "get",
                {
                    "item_id": evidence["items"][0]["item_id"],
                    "max_chars": 20,
                },
            )
            assert not response.is_error
            page = json.loads(response.content[0].text)
            assert len(page["text"]) <= 20
            response = await session.call_tool(
                "validate_answer",
                {
                    "task_id": "stdio-probe",
                    "answer": {
                        "findings": [
                            {
                                "category": "知识主题",
                                "statement": "Synthetic probe",
                                "basis": "inference",
                                "confidence": "low",
                                "evidence": [{"item_id": "missing", "quote": "absent"}],
                            }
                        ]
                    },
                },
            )
            invalid = json.loads(response.content[0].text)
            assert invalid["status"] == "repair_required"
            assert invalid["issues"][0]["code"] == "source_not_read"
            response = await session.call_tool(
                "validate_answer",
                {
                    "task_id": "stdio-probe",
                    "validation_id": invalid["validation_id"],
                    "answer": {"findings": []},
                },
            )
            assert (
                json.loads(response.content[0].text)["status"]
                == "insufficient_evidence"
            )
            if profile == "agent":
                response = await session.call_tool(
                    "validate_answer",
                    {
                        "task_id": "stdio-save",
                        "answer": {
                            "findings": [
                                {
                                    "category": "知识主题",
                                    "statement": "Synthetic protocol candidate",
                                    "basis": "inference",
                                    "confidence": "low",
                                    "evidence": [
                                        {
                                            "item_id": page["item_id"],
                                            "quote": page["text"],
                                        }
                                    ],
                                }
                            ]
                        },
                    },
                )
                validated = json.loads(response.content[0].text)
                assert validated["valid"]
                arguments = {
                    "task_id": "stdio-save",
                    "validation_id": validated["validation_id"],
                    "question": "pack synthetic protocol check",
                }
                response = await session.call_tool("submit_answer", arguments)
                candidate = json.loads(response.content[0].text)
                assert candidate["review_state"] == "unreviewed"
                response = await session.call_tool("submit_answer", arguments)
                assert json.loads(response.content[0].text) == candidate
            print(
                json.dumps(
                    {
                        "stdio": "passed",
                        "tools": sorted(names),
                        "profile": profile,
                        "model_calls": 0,
                    }
                )
            )
            return
        response = await session.call_tool("ask", {"question": "pack"})
        assert not response.is_error
        plan = json.loads(response.content[0].text)
        assert plan["status"] == "planned" and plan["metering"]["calls"] == 0
        response = await session.call_tool(
            "feedback",
            {
                "run_id": plan["run_id"],
                "verdict": "needs_more",
                "note": "synthetic protocol check",
            },
        )
        assert not response.is_error
        assert json.loads(response.content[0].text)["verdict"] == "needs_more"
        print(
            json.dumps(
                {
                    "stdio": "passed",
                    "tools": sorted(names),
                    "retrieved_count": evidence["count"],
                    "model_calls": 0,
                }
            )
        )


if __name__ == "__main__":
    asyncio.run(check())
