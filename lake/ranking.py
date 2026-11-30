"""Rank fusion for independently scored retrieval channels."""

from __future__ import annotations

from collections.abc import Mapping, Sequence


def fuse_rankings(
    channels: Mapping[str, Sequence[str]], *, rank_constant: int = 60
) -> dict[str, dict]:
    """Return equal-weight RRF scores and per-channel rank contributions.

    Each ID votes at most once per channel. Channel scores are intentionally not
    added: BM25 and substring hit counts have incompatible scales. A fused score
    is a relative ranking signal, never a probability or source-trust measure.
    Caller-owned rankings are not modified. Final ties should use stable IDs.
    """
    if type(rank_constant) is not int or rank_constant < 1:
        raise ValueError("rank_constant must be positive")
    candidates = {}
    for name, ids in channels.items():
        for rank, key in enumerate(dict.fromkeys(ids), 1):
            candidate = candidates.setdefault(key, {"score": 0.0, "channels": {}})
            contribution = 1 / (rank_constant + rank)
            candidate["score"] += contribution
            candidate["channels"][name] = {"rank": rank, "rrf": contribution}
    return candidates
