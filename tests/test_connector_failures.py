"""Partial platform pulls must fail instead of replacing complete evidence."""

import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from connectors.notion.adapter import NotionConnector
from connectors.pagination import IncompletePullError, RequestBudget


def test_notion_nested_http_error_is_propagated():
    def handler(request):
        if "/root/" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "results": [{"id": "child", "has_children": True}],
                    "has_more": False,
                },
            )
        return httpx.Response(503, text="private failure")

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(httpx.HTTPStatusError),
    ):
        NotionConnector(token="synthetic")._list_blocks(client, "root")


@pytest.mark.parametrize("mode", ["missing", "repeated", "cycle", "budget"])
def test_notion_traversal_limits_fail_closed(mode):
    def handler(request):
        if mode == "cycle":
            return httpx.Response(
                200, json={"results": [{"id": "root", "has_children": True}]}
            )
        return httpx.Response(
            200,
            json={
                "results": [],
                "has_more": True,
                "next_cursor": None if mode == "missing" else "again",
            },
        )

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(IncompletePullError),
    ):
        NotionConnector(token="synthetic")._list_blocks(
            client, "root", budget=RequestBudget(0 if mode == "budget" else 10)
        )


@pytest.mark.parametrize("connector", ["notion", "calendar"])
@pytest.mark.parametrize(
    "failure", ["missing_config", "invalid_json", "missing_fixture"]
)
def test_scripts_persist_errors_without_private_exception_messages(
    tmp_path, connector, failure
):
    root = Path(__file__).resolve().parents[1]
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("NOTION_", "CALENDAR_", "GOOGLE_", "EVIDPLANE_S3_"))
    }
    env["EVIDPLANE_RAW_BACKEND"] = "local"
    args = [
        sys.executable,
        str(root / "scripts" / f"ingest_{connector}.py"),
        "--db",
        str(tmp_path / "lake.db"),
        "--raw-root",
        str(tmp_path / "raw"),
    ]
    if failure != "missing_config":
        fixture = tmp_path / "PRIVATE-SIGNED-URL-token-abcdef.json"
        if failure == "invalid_json":
            fixture.write_text("private body not valid json")
        args += ["--fixture", str(fixture)]
    result = subprocess.run(
        args, env=env, capture_output=True, text=True, check=False, timeout=20
    )
    assert result.returncode in (1, 2)
    errors = list((tmp_path / "raw").rglob("*.json"))
    assert len(errors) == 1
    payload = json.loads(errors[0].read_text())
    assert payload["stage"] in ("config", "pull")
    assert "PRIVATE-SIGNED" not in json.dumps(payload) + result.stderr
    assert "private body" not in json.dumps(payload) + result.stderr
    assert not (tmp_path / "lake.db").exists()
