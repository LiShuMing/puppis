"""Bounded lexical retrieval settings, independent of final context size."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True)
class SearchConfig:
    """Settings for one local retrieval; never enables model or network calls.

    legacy reproduces previous query parsing, prefix matching, substring recall,
    pool sizing and excerpt selection for paired evaluation. It ignores the
    optional Chinese index. diagnostics adds IDs/scores/timing outside the evidence budget;
    callers should treat even ID-only diagnostics as private derived artifacts.
    """

    candidate_limit: int = 40
    rank_constant: int = 60
    diagnostics: bool = False
    legacy: bool = False
    interpret_constraints: bool = True
    reference_time: str | None = None
    timezone: str = "Asia/Shanghai"
    use_chunks: bool = True
    rerank: bool = False
    deduplicate: bool = False
    semantic_mode: str = "fallback"

    def __post_init__(self) -> None:
        if self.semantic_mode not in {"fallback", "fuse"}:
            raise ValueError("semantic_mode must be fallback or fuse")
        if (
            type(self.candidate_limit) is not int
            or not 1 <= self.candidate_limit <= 100
        ):
            raise ValueError("candidate_limit must be 1..100")
        if type(self.rank_constant) is not int or not 1 <= self.rank_constant <= 1000:
            raise ValueError("rank_constant must be 1..1000")
        if type(self.diagnostics) is not bool or type(self.legacy) is not bool:
            raise ValueError("diagnostics and legacy must be bool")
        if (
            type(self.interpret_constraints) is not bool
            or type(self.use_chunks) is not bool
            or type(self.rerank) is not bool
            or type(self.deduplicate) is not bool
        ):
            raise ValueError("interpret_constraints and use_chunks must be bool")
        if self.reference_time is not None and (
            not isinstance(self.reference_time, str)
            or datetime.fromisoformat(self.reference_time).tzinfo is None
        ):
            raise ValueError("reference_time must be an ISO timestamp with timezone")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, TypeError) as exc:
            raise ValueError("unknown query timezone") from exc

    def pool_size(self, output_limit: int) -> int:
        """Return each channel's pool ceiling; legacy follows the output limit."""
        return output_limit * 5 if self.legacy else self.candidate_limit
