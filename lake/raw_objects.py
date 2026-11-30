"""Stable raw serialization and bounded, immutable local object publication."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MAX_OBJECT_BYTES = 64 * 1024 * 1024


def serialize_payload(payload: dict[str, Any] | bytes | str) -> bytes:
    """Preserve the serialization contract used by existing stored hashes."""
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, str):
        return payload.encode("utf-8")
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2).encode(
        "utf-8"
    )


def component(value: str) -> str:
    """Encode opaque IDs without path traversal or sanitized-ID collisions."""
    readable = re.sub(r"[^A-Za-z0-9_-]", "_", value)[:100] or "item"
    return f"{readable}-{hashlib.sha256(value.encode()).hexdigest()[:12]}"


def year_month(when: datetime | None) -> tuple[str, str]:
    """Keep the supplied calendar month, treating naive timestamps as UTC."""
    when = when or datetime.now(UTC)
    return f"{when.year:04d}", f"{when.month:02d}"


def verify_bytes(data: bytes, digest: str) -> bytes:
    """Reject oversized or corrupt objects, including legacy locations."""
    if len(data) > MAX_OBJECT_BYTES:
        raise ValueError("raw object exceeds size limit")
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("raw object is corrupt: checksum verification failed")
    return data


def read_verified(path: Path, digest: str) -> bytes:
    """Read at most one bounded object and verify its full SHA-256."""
    with path.open("rb") as handle:
        return verify_bytes(handle.read(MAX_OBJECT_BYTES + 1), digest)


def publish_immutable(path: Path, data: bytes) -> None:
    """Publish without replacement; racing writers must agree on the bytes."""
    digest = hashlib.sha256(data).hexdigest()
    verify_bytes(data, digest)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temp_path = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temp_path, path)
        except FileExistsError:
            read_verified(path, digest)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
