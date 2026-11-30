"""Compatibility name for the now-default immutable local raw store."""

from lake.raw_store import LocalRawStore


class VersionedLocalRawStore(LocalRawStore):
    """Preserve the content-addressed paths used by earlier ChatGPT imports."""
