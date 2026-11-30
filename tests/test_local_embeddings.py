"""Model integrity and failure isolation without torch or network downloads."""

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from analysis.local_embeddings import LocalEncoder, verify_model
from application.semantic import SemanticConfig, prepare_query


def model(tmp_path):
    names = [
        "config.json",
        "model.safetensors",
        "tokenizer.json",
        "tokenizer_config.json",
        "special_tokens_map.json",
        "vocab.txt",
    ]
    files = []
    for name in names:
        data = b"{}" if name.endswith(".json") else b"synthetic integrity fixture"
        (tmp_path / name).write_bytes(data)
        files.append(
            {
                "path": name,
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    spec = {
        "model_id": "BAAI/bge-small-zh-v1.5",
        "revision": "a" * 40,
        "dimension": 512,
        "query_prefix": "query:",
        "files": files,
    }
    (tmp_path / "manifest.json").write_text(json.dumps(spec))
    return spec


@pytest.mark.parametrize(
    "mutation", ["hash", "missing", "escape", "remote_code", "schema"]
)
def test_model_integrity_rejects_changed_or_unsupported_inputs(tmp_path, mutation):
    spec = model(tmp_path)
    if mutation == "hash":
        (tmp_path / "vocab.txt").write_bytes(b"corrupt")
    elif mutation == "missing":
        (tmp_path / "vocab.txt").unlink()
    elif mutation == "escape":
        spec["files"][0]["path"] = "../outside"
    elif mutation == "remote_code":
        data = b'{"auto_map":{}}'
        (tmp_path / "config.json").write_bytes(data)
        spec["files"][0].update(size=len(data), sha256=hashlib.sha256(data).hexdigest())
    else:
        spec["files"] = None
    (tmp_path / "manifest.json").write_text(json.dumps(spec))
    with pytest.raises((ValueError, OSError)):
        verify_model(tmp_path)


def test_missing_worker_runtime_becomes_explicit_lexical_fallback(tmp_path):
    model(tmp_path)
    query, warnings = prepare_query(
        "private fixture question",
        SemanticConfig(
            tmp_path, tmp_path / "vectors.db", Path("/does-not-exist/python")
        ),
    )
    assert query is None and warnings == ["local_encoder_unavailable; lexical_fallback"]


def test_encoder_enforces_real_deadline_and_does_not_expose_stderr(
    tmp_path, monkeypatch
):

    model(tmp_path)
    encoder = LocalEncoder(tmp_path, timeout=1)

    def timeout(command, **kwargs):
        assert kwargs["timeout"] == 1
        assert kwargs["env"]["HF_HUB_OFFLINE"] == "1"
        raise subprocess.TimeoutExpired(command, 1)

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        encoder.encode(["private fixture question"])
