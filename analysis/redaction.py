"""Remove credential patterns from text before model calls or artifact storage."""

from __future__ import annotations

import re

from norma.security import DEFAULT_REDACTION_RULES, RedactionRule, Redactor

_PUPPIS_REDACTION_RULES: tuple[RedactionRule, ...] = (
    RedactionRule(
        name="puppis_provider_keys",
        pattern=re.compile(
            r"\b(?:sk-[A-Za-z0-9_-]{12,}|AKIA[A-Z0-9]{16}|LTAI[A-Za-z0-9]{12,})\b"
        ),
        replacement="[REDACTED_SECRET]",
    ),
    RedactionRule(
        name="puppis_bearer",
        pattern=re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{12,}"),
        replacement="Bearer [REDACTED_SECRET]",
    ),
    RedactionRule(
        name="puppis_env_kv",
        pattern=re.compile(
            r"(?im)(\b[A-Z][A-Z0-9_]*(?:API_KEY|ACCESS_KEY|SECRET|TOKEN|PASSWORD)\s*[=:]\s*)[^\n,;]+"
        ),
        replacement=r"\1[REDACTED_SECRET]",
    ),
    *DEFAULT_REDACTION_RULES,
)

_REDACTOR = Redactor(rules=_PUPPIS_REDACTION_RULES)


def redact(text: str, secret: str = "") -> str:
    """Mask an exact secret and recognizable credential patterns via ``norma.security``."""
    if secret:
        text = text.replace(secret, "[REDACTED_SECRET]")
    return _REDACTOR.redact_text(text)
