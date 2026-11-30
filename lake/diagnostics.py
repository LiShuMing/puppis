"""Best-effort connector diagnostics with no exception text or request secrets."""

from __future__ import annotations

from uuid import uuid4

from lake.raw_store import RawStore


def record_failure(
    store: RawStore, connector_id: str, stage: str, error: Exception, *, mode: str
) -> str | None:
    """Return a durable error URI, or None when diagnostics also fail.

    Exception strings can contain signed URLs, response bodies or credentials;
    retain only the stage, exception class and selected non-secret mode.
    """
    try:
        return store.write_error(
            connector_id,
            f"{stage}-{uuid4().hex}",
            {"stage": stage, "error": type(error).__name__, "mode": mode},
        )
    except Exception:  # noqa: BLE001
        return None
