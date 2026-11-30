"""Validated model configuration; reads allowlisted assignments without a shell."""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class LLMConfig:
    """Model endpoint and request timeout; the API key is excluded from repr."""

    base_url: str
    api_key: str = field(repr=False)
    model: str
    timeout: float = 120


def load_config(path: Path) -> LLMConfig:
    """Read allowlisted assignments without executing or expanding shell commands.

    Args:
        path: UTF-8 configuration file, at most 64 KiB. Nonempty allowlisted
            process environment values override assignments in this file.

    Returns:
        Configuration with an HTTPS endpoint and a timeout of 1..300 seconds.

    Raises:
        OSError: The configuration file cannot be accessed.
        ValueError: The file is too large or a required setting is invalid.
    """
    allowed = {"LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "LLM_TIMEOUT"}
    values: dict[str, str] = {}
    if path.stat().st_size > 65536:
        raise ValueError("configuration exceeds size limit")
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"\s*(?:export\s+)?(LLM_[A-Za-z0-9_]+)\s*=\s*(.*)", line)
        if not match or match[1] not in allowed:
            continue
        lexer = shlex.shlex(match[2], posix=True)
        lexer.whitespace_split = True
        lexer.commenters = "#"
        parts = list(lexer)
        values[match[1]] = " ".join(parts)
    for name in allowed:
        if os.environ.get(name):
            values[name] = os.environ[name]
    if not all(values.get(k) for k in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL")):
        raise ValueError("required LLM configuration is missing")
    endpoint = urlsplit(values["LLM_BASE_URL"])
    if (
        endpoint.scheme != "https"
        or not endpoint.hostname
        or endpoint.username
        or endpoint.query
        or endpoint.fragment
    ):
        raise ValueError(
            "LLM_BASE_URL must be an HTTPS endpoint without credentials/query"
        )
    timeout = float(values.get("LLM_TIMEOUT", "120"))
    if not 1 <= timeout <= 300:
        raise ValueError("LLM_TIMEOUT must be between 1 and 300 seconds")
    return LLMConfig(
        values["LLM_BASE_URL"].rstrip("/"),
        values["LLM_API_KEY"],
        values["LLM_MODEL"],
        timeout,
    )
