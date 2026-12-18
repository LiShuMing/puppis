"""Rank fusion for independently scored retrieval channels via ``norma``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from norma.retrieval import fuse_channels


def fuse_rankings(
    channels: Mapping[str, Sequence[str]], *, rank_constant: int = 60
) -> dict[str, dict]:
    """Return equal-weight RRF scores and per-channel rank contributions.

    Delegates core RRF computation to :func:`norma.retrieval.fuse_channels` while
    preserving the legacy dictionary shape expected by ``lake.retrieval``.
    """
    hits = fuse_channels(channels, rrf_k=rank_constant)
    return {
        hit.doc_id: {
            "score": hit.score,
            "channels": {
                name: {"rank": rank, "rrf": hit.channel_contributions[name]}
                for name, rank in hit.channel_ranks.items()
            },
        }
        for hit in hits
    }
