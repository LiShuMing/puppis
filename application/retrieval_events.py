"""Private retrieval identities and opt-in, body-free operational events."""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from lake.search_config import SearchConfig


def fingerprint(text: str) -> str:
    """Return a deterministic digest; hashes of private data remain private."""
    return hashlib.sha256(text.encode()).hexdigest()


def implementation_identity() -> str:
    """Hash the bounded implementation files used by retrieval and encoding."""
    root = Path(__file__).resolve().parents[1]
    names = (
        "lake/retrieval.py",
        "lake/search_config.py",
        "lake/lexical_channels.py",
        "lake/query_constraints.py",
        "lake/query_analysis.py",
        "lake/passages.py",
        "lake/ranking.py",
        "lake/chunk_index.py",
        "lake/vector_index.py",
        "lake/reranking.py",
        "application/retrieval.py",
        "application/semantic.py",
        "analysis/local_embeddings.py",
        "application/retrieval_events.py",
        "lake/knowledge_index.py",
    )
    digest = hashlib.sha256()
    for name in names:
        path = root / name
        if path.stat().st_size > 1024**2:
            raise ValueError("retrieval source exceeds identity size limit")
        digest.update(name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def append_event(path: Path, event: dict) -> None:
    """Append one <=64KiB event, refusing symlinks and non-private log files."""
    payload = (json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n").encode()
    if len(payload) > 65536:
        raise ValueError("event exceeds 64 KiB")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        if os.fstat(fd).st_mode & 0o077:
            raise OSError("event log must be private")
        if os.write(fd, payload) != len(payload):
            raise OSError("short retrieval event write")
    finally:
        os.close(fd)


def finish(
    bundle: dict,
    question: str,
    *,
    config: SearchConfig | None,
    started: float,
    parameters: dict,
    shadow: dict | None = None,
) -> dict:
    """Attach version metadata; optionally append an event without plaintext."""
    event = {
        "schema_version": 1,
        "event": "retrieval",
        "event_id": uuid4().hex,
        "created_at": datetime.now(UTC).isoformat(),
        "question_sha256": fingerprint(question),
        "implementation_sha256": implementation_identity(),
        "config": asdict(config or SearchConfig()),
        "parameters_sha256": fingerprint(
            json.dumps(parameters, sort_keys=True, ensure_ascii=False)
        ),
        "pipeline": bundle["retrieval"],
        "semantic_routing": bundle.get("semantic_routing"),
        "index_versions": bundle.get("index_versions"),
        "model_index": bundle.get("vector_index"),
        "selected": [
            {
                "id_sha256": fingerprint(i["item_id"]),
                "version_sha256": i.get("version_sha256"),
            }
            for i in bundle["items"]
        ],
        "reviewed_count": len(bundle.get("reviewed_knowledge", [])),
        "reviewed_sha256": fingerprint(
            json.dumps(
                bundle.get("reviewed_knowledge", []), sort_keys=True, ensure_ascii=False
            )
        ),
        "warnings": bundle["warnings"][:32],
        "elapsed_ms": (time.monotonic() - started) * 1000,
        "shadow": shadow,
    }
    target = os.environ.get("EVIDPLANE_RETRIEVAL_EVENTS")
    bundle["retrieval_metadata"] = {
        k: v
        for k, v in event.items()
        if k not in {"event_id", "created_at", "elapsed_ms"}
    }
    if target:
        bundle["retrieval_event"] = event
        try:
            append_event(Path(target), event)
        except (OSError, ValueError):
            bundle["warnings"].append("retrieval_event_write_failed")
    return bundle
