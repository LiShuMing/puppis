"""Configured-model budgets and cache behavior without external requests."""

from __future__ import annotations

import json

import httpx
import pytest

from analysis.config import LLMConfig
from analysis.qa import QAClient


@pytest.mark.parametrize("bound", ["calls", "input"])
def test_request_budgets_allow_cache_hits_without_new_charges(
    tmp_path, monkeypatch, bound
):
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '{"value":"synthetic"}'},
                    }
                ],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                },
            },
        )

    original = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: original(transport=httpx.MockTransport(respond), **kw),
    )
    client = QAClient(
        LLMConfig("https://example.invalid/v1", "test-key", "mock"), tmp_path
    )
    payloads = (
        [{"question": f"synthetic {n}"} for n in range(4)]
        if bound == "calls"
        else [{"question": "x" * 25000}, {"question": "y" * 25000}]
    )
    for payload in payloads[:-1]:
        assert client.complete("system", payload, max_tokens=20) == {
            "value": "synthetic"
        }
    before = client.stats()
    with pytest.raises(RuntimeError, match="budget"):
        client.complete("system", payloads[-1], max_tokens=20)
    assert client.stats() == before
    assert len(requests) == len(payloads) - 1

    cached = client.complete("system", payloads[0], max_tokens=20)
    assert cached == {"value": "synthetic"}
    after = client.stats()
    assert after == {**before, "cache_hits": before["cache_hits"] + 1}
    assert len(requests) == len(payloads) - 1
    assert after["usage"]["total_tokens"] == 15 * len(requests)
    assert after["unknown_usage_calls"] == 0
    # A consumer of stats must not be able to alter future usage reports.
    after["usage"]["total_tokens"] = -1
    assert client.stats()["usage"]["total_tokens"] == 15 * len(requests)
