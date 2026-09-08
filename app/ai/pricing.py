"""Per-model pricing so every generation carries a rupee cost in the ledger.

Prices are INR per 1M tokens, taken from docs/COST_ANALYSIS.md. Gemini bills
thinking tokens as output; sarvam-105b folds hidden reasoning into
completion_tokens, so "output" covers both on either provider.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Dict, NamedTuple, Set

logger = logging.getLogger(__name__)


class ModelPrice(NamedTuple):
    input_inr_per_m: Decimal
    output_inr_per_m: Decimal


PRICES_INR_PER_M: Dict[str, ModelPrice] = {
    "sarvam-105b": ModelPrice(Decimal("29.28"), Decimal("73.20")),
    "gemini-3.5-flash": ModelPrice(Decimal("142.50"), Decimal("855.00")),
    "gemini-3.5-flash-lite": ModelPrice(Decimal("28.50"), Decimal("237.50")),
}

_ONE_MILLION = Decimal(1_000_000)
_warned_unknown: Set[str] = set()


def cost_inr(model: str, prompt_tokens: int, completion_tokens: int,
             thinking_tokens: int = 0) -> Decimal:
    """Rupee cost of one generation, quantised to 4 dp (the ledger column).
    An unknown model costs 0 and warns once per process, so a renamed model
    shows up in logs rather than as a silently free line in the ledger."""
    price = PRICES_INR_PER_M.get(model or "")
    if price is None:
        if model not in _warned_unknown:
            _warned_unknown.add(model)
            logger.warning(f"ai pricing: no price for model {model!r}; recording cost_inr=0")
        return Decimal("0.0000")
    total = (Decimal(prompt_tokens or 0) * price.input_inr_per_m
             + Decimal((completion_tokens or 0) + (thinking_tokens or 0)) * price.output_inr_per_m)
    return (total / _ONE_MILLION).quantize(Decimal("0.0001"))
