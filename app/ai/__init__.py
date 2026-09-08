"""AI gateway package — the one door every LLM call goes through.

    gateway   provider registry, retries, truncation ladder, breaker, ledger
    prompts   versioned prompt files + the single org-context renderer
    pricing   INR cost per generation
    ledger    one `llm_generations` row per attempt
    tracing   optional Langfuse spans
    errors    TruncatedError / AnalysisFailed / CircuitOpenError / ...
"""

from app.ai.errors import AnalysisFailed, CircuitOpenError, GatewayError, SttTimeoutError, TruncatedError

__all__ = ["AnalysisFailed", "CircuitOpenError", "GatewayError", "SttTimeoutError", "TruncatedError"]
