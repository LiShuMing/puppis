"""Fail-closed limits shared by platform pagination and nested traversal."""

from __future__ import annotations

from dataclasses import dataclass


class IncompletePullError(RuntimeError):
    """A platform response cannot be safely treated as a complete pull."""


@dataclass
class RequestBudget:
    """Bound all requests across a single pull, including nested block calls."""

    remaining: int = 1000

    def consume(self) -> None:
        """Reject work before it exceeds the configured request budget."""
        if self.remaining <= 0:
            raise IncompletePullError("connector request limit exceeded")
        self.remaining -= 1


def next_cursor(value: object, seen: set[str]) -> str:
    """Reject missing, malformed and repeated continuation tokens."""
    if not isinstance(value, str) or not value or value in seen:
        raise IncompletePullError("missing or repeated pagination cursor")
    seen.add(value)
    return value
