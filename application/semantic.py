"""Optional offline model orchestration, shared by CLI and MCP callers."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from analysis.local_embeddings import LocalEncoder
from lake.vector_index import VectorQuery


@dataclass(frozen=True)
class SemanticConfig:
    """Opt-in model/index paths; absence leaves the lexical default unchanged."""

    model_dir: Path
    index: Path
    python: Path | None = None
    min_score: float = 0.65

    @classmethod
    def from_environment(cls) -> SemanticConfig | None:
        """Read only the explicit local semantic settings; never fetch files."""
        if os.environ.get("EVIDPLANE_SEMANTIC") != "1":
            return None
        model, index = (
            os.environ.get("EVIDPLANE_MODEL_DIR"),
            os.environ.get("EVIDPLANE_VECTOR_INDEX"),
        )
        if not model or not index:
            raise ValueError("semantic model and index paths required")
        python = os.environ.get("EVIDPLANE_EMBEDDING_PYTHON")
        return cls(
            Path(model),
            Path(index),
            Path(python) if python else None,
            float(os.environ.get("EVIDPLANE_MIN_VECTOR_SCORE", "0.65")),
        )


def prepare_query(
    question: str, config: SemanticConfig
) -> tuple[VectorQuery | None, list[str]]:
    """Encode locally with a real deadline, returning a safe lexical fallback."""
    try:
        encoder = LocalEncoder(config.model_dir, python=config.python)
        vector = encoder.encode([question], query=True)[0]
        return VectorQuery(
            config.index, encoder.identity, tuple(vector), config.min_score
        ), []
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
        return None, ["local_encoder_unavailable; lexical_fallback"]
