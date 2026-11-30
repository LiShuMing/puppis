"""Remove credential patterns from text before model calls or artifact storage."""

from __future__ import annotations

import re


def redact(text: str, secret: str = "") -> str:
    """Mask an exact secret and recognizable credential patterns in plain text.

    Replacement is deliberately lossy: callers must not treat a masked string as
    a literal citation. This is not a general personal-data anonymizer and does
    not replace choosing bounded, relevant evidence before transmission.
    """
    if secret:
        text = text.replace(secret, "[REDACTED_SECRET]")
    text = re.sub(
        r"\b(?:sk-[A-Za-z0-9_-]{12,}|AKIA[A-Z0-9]{16}|LTAI[A-Za-z0-9]{12,})\b",
        "[REDACTED_SECRET]",
        text,
    )
    text = re.sub(
        r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{12,}", "Bearer [REDACTED_SECRET]", text
    )
    text = re.sub(
        r"(?im)(\b[A-Z][A-Z0-9_]*(?:API_KEY|ACCESS_KEY|SECRET|TOKEN|PASSWORD)\s*[=:]\s*)[^\n,;]+",
        r"\1[REDACTED_SECRET]",
        text,
    )
    return text
