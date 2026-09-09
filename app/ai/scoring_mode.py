"""Which scoring path `LeadAnalyzer` takes.

    facts  (default)  Stage A extracts evidence-bound facts at temperature 0,
                      Stage B (app.ai.rubric) turns them into scores. Every
                      number is arithmetic over booleans and counts.
    llm               the pre-Phase-5 path: the model emits the scores
                      directly (app/ai/prompts/scoring.md). Kept so
                      scripts/score_variance.py can compare both on the same
                      call, and as the rollback switch.

Read from the environment rather than app.config.Settings because config.py
belongs to another phase's file ownership; move it there when that settles.
"""

from __future__ import annotations

import logging
import os
from typing import Literal

logger = logging.getLogger(__name__)

ScoringMode = Literal["facts", "llm"]

SCORING_MODE_ENV = "SCORING_MODE"
DEFAULT_SCORING_MODE: ScoringMode = "facts"
_MODES: frozenset[str] = frozenset({"facts", "llm"})


def scoring_mode() -> ScoringMode:
    raw = os.environ.get(SCORING_MODE_ENV, "").strip().lower()
    if not raw:
        return DEFAULT_SCORING_MODE
    if raw not in _MODES:
        logger.warning(f"{SCORING_MODE_ENV}={raw!r} is not one of {sorted(_MODES)}; using {DEFAULT_SCORING_MODE}")
        return DEFAULT_SCORING_MODE
    return raw  # type: ignore[return-value]


__all__ = ["ScoringMode", "SCORING_MODE_ENV", "DEFAULT_SCORING_MODE", "scoring_mode"]
