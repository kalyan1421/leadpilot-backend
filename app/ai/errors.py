"""Exception types shared by the AI gateway and everything that calls it."""

from __future__ import annotations

from typing import Optional


class TruncatedError(Exception):
    """The generation hit its output-token ceiling before it finished the
    structured answer. ONE class for every provider: hidden reasoning shares
    the budget on both sarvam-105b and Gemini 3, so the remedy is identical —
    escalate the budget and re-issue; a retry at the same budget can only
    truncate again. Raised by the transport adapters, handled by the gateway.
    """

    def __init__(self, message: str, *, max_tokens: Optional[int] = None,
                 completion_tokens: Optional[int] = None):
        super().__init__(message)
        self.max_tokens = max_tokens
        self.completion_tokens = completion_tokens


class CircuitOpenError(RuntimeError):
    """The provider's circuit breaker is open — recent calls failed in a row,
    so the gateway refuses new ones for the cooldown instead of piling more
    doomed multi-minute generations onto a struggling upstream."""


class GatewayError(RuntimeError):
    """A structured generation failed after the gateway's retries. The message
    keeps the legacy "<stage> failed after retries: <cause>" shape callers and
    tests already match on."""


class AnalysisFailed(Exception):
    """`analyze_call_strict` could not produce a real analysis. Carries the
    reason so the caller can persist a FAILED status instead of a fake
    all-zero analysis (see lead_analyzer.analyze_call for the shim)."""

    def __init__(self, reason: str, *, cause: Optional[BaseException] = None):
        super().__init__(reason)
        self.reason = reason
        self.cause = cause


class SttTimeoutError(RuntimeError):
    """A Sarvam batch STT job did not finish inside the wait ceiling."""
