"""The one door every LLM call goes through.

Before this module, `lead_analyzer`, `memory_bubble`, `precall_brief` and
`sarvam._identify_roles` each carried their own copy of
`if provider == "gemini": gemini_extract(...) else: sarvam_extract(...)`,
their own retry loop, their own truncation ladder (two of which were no-ops
on Gemini because the transport floored the budget at 32,768), and logged
one unjoinable INFO line per call. The gateway owns all of that once:

  * provider registry            `get_provider()` reads REASONING_PROVIDER
  * ONE truncation error         `TruncatedError` (both adapters raise it)
  * retry with backoff + jitter  transient failures only
  * escalation ladder            x2 per truncation up to a per-stage ceiling
  * per-provider semaphore       AI_MAX_CONCURRENCY_<PROVIDER>, default 4
  * circuit breaker              open after 5 consecutive failures for 60 s
  * cost + ledger + tracing      one `llm_generations` row per attempt

`sarvam.py` and `gemini.py` are transport adapters: key rotation, request
shape, response parsing. They return an `ExtractResult` and raise
`TruncatedError`; everything else is here.

Concurrency note: the semaphore is a `threading.Semaphore`, so it bounds one
process. Phase 1 (Celery workers) makes it Redis-backed so the cap holds
across workers; the interface here does not change for that.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import os
import random
import threading
import time
from decimal import Decimal
from typing import Any, Callable, Dict, Iterator, List, Literal, Optional, Protocol, Type, Union

from pydantic import BaseModel, ConfigDict

from app.ai import ledger, tracing
from app.ai.errors import CircuitOpenError, GatewayError, TruncatedError
from app.ai.pricing import cost_inr
from app.ai.prompts import Prompt, load_prompt
from app.config import settings

logger = logging.getLogger(__name__)

# Sampling temperature for every structured extraction, on every provider.
# Sarvam has sent 0.1 since 2026-09-07 (measured: the same transcript scored
# BANT 52-90 across runs at the provider default). Gemini hardcoded 0.2 in
# its transport; it now shares this constant so a provider switch is not also
# a silent temperature change. Callers may override per call.
EXTRACT_TEMPERATURE = 0.1

# Transient-failure retries (network blips, 5xx, junk payloads). Truncations
# are NOT counted here — they escalate the budget instead (see the ladder).
MAX_RETRIES = 2
RETRY_BASE_SECONDS = 2.0
RETRY_JITTER_SECONDS = 0.5

# Escalation ladder: each truncation doubles the output budget until the
# caller's ceiling. The analyzer's measured 32k floor / 64k ceiling live in
# lead_analyzer; other stages default to a three-rung ladder from their floor.
TOKEN_ESCALATION = 2

# Circuit breaker per provider: after this many CONSECUTIVE failures the
# gateway refuses calls for the cooldown, then lets ONE probe through.
BREAKER_FAILURE_THRESHOLD = 5
BREAKER_COOLDOWN_SECONDS = 60.0

DEFAULT_MAX_CONCURRENCY = 4

FinishReason = Literal["stop", "length", "error"]
SchemaLike = Union[Dict[str, Any], Type[BaseModel]]


# ---------------------------------------------------------------------------
# Value types
# ---------------------------------------------------------------------------

class Generation(BaseModel):
    """What a structured call returns: the parsed payload plus everything the
    ledger, the cost report and the eval harness need to reproduce it."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    parsed: Any                      # dict, or an instance of the schema model
    raw: str
    model: str
    provider: str
    prompt_name: str
    prompt_version: str
    prompt_sha256: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    thinking_tokens: int = 0
    latency_ms: int = 0
    cost_inr: Decimal = Decimal("0.0000")
    finish_reason: FinishReason = "stop"
    attempt: int = 1
    max_output_tokens: int = 0
    temperature: float = EXTRACT_TEMPERATURE


class ExtractResult(dict):
    """The transport adapters' return value: the parsed structured payload
    (a plain dict, so every existing caller and test stub that expects a dict
    keeps working) carrying the transport metadata as attributes. A bare dict
    from a stub is accepted too — the gateway then records zero usage."""

    def __init__(self, parsed: Dict[str, Any], *, raw: str = "", model: str = "",
                 prompt_tokens: int = 0, completion_tokens: int = 0,
                 thinking_tokens: int = 0, finish_reason: FinishReason = "stop"):
        super().__init__(parsed)
        self.raw = raw
        self.model = model
        self.prompt_tokens = prompt_tokens or 0
        self.completion_tokens = completion_tokens or 0
        self.thinking_tokens = thinking_tokens or 0
        self.finish_reason = finish_reason


class Provider(Protocol):
    name: str

    def default_model(self) -> str: ...

    def generate_structured(
        self, *, prompt: Prompt, schema: SchemaLike, input_text: str, stage: str,
        max_output_tokens: int, ceiling: Optional[int] = None,
        temperature: Optional[float] = None, call_id: Optional[str] = None,
        org_id: Optional[str] = None, model: Optional[str] = None,
        system_extra: str = "", messages: Optional[List[Dict[str, str]]] = None,
        max_retries: Optional[int] = None,
    ) -> Generation: ...


# ---------------------------------------------------------------------------
# Ledger context — call_id / org_id travel with the request, not the signature
# ---------------------------------------------------------------------------

_generation_ctx: contextvars.ContextVar[Dict[str, Optional[str]]] = contextvars.ContextVar(
    "ai_generation_ctx", default={}
)


@contextlib.contextmanager
def generation_context(*, call_id: Optional[str] = None, org_id: Optional[str] = None) -> Iterator[None]:
    """Attach call_id / org_id to every generation made inside the block. A
    ContextVar rather than a parameter so `LeadAnalyzer._call` keeps its
    signature; code that fans out to worker threads must carry the context
    across with `contextvars.copy_context().run` (lead_analyzer does)."""
    token = _generation_ctx.set({"call_id": call_id, "org_id": org_id})
    try:
        yield
    finally:
        _generation_ctx.reset(token)


def current_context() -> Dict[str, Optional[str]]:
    return dict(_generation_ctx.get())


# ---------------------------------------------------------------------------
# Resilience primitives (per provider)
# ---------------------------------------------------------------------------

class CircuitBreaker:
    """closed → (N consecutive failures) → open → (cooldown) → half-open
    → one probe: success closes, failure re-opens."""

    def __init__(self, name: str, *, threshold: int = BREAKER_FAILURE_THRESHOLD,
                 cooldown: float = BREAKER_COOLDOWN_SECONDS,
                 clock: Callable[[], float] = time.monotonic):
        self.name = name
        self.threshold = threshold
        self.cooldown = cooldown
        self._clock = clock
        self._lock = threading.Lock()
        self.state: Literal["closed", "open", "half_open"] = "closed"
        self.consecutive_failures = 0
        self._opened_until = 0.0
        self._probe_in_flight = False

    def acquire(self) -> None:
        with self._lock:
            if self.state == "open":
                if self._clock() < self._opened_until:
                    raise CircuitOpenError(
                        f"{self.name} circuit is open after {self.consecutive_failures} consecutive "
                        f"failures; retry after {self._opened_until - self._clock():.0f}s"
                    )
                self.state = "half_open"
                self._probe_in_flight = True
                return
            if self.state == "half_open":
                if self._probe_in_flight:
                    raise CircuitOpenError(f"{self.name} circuit is half-open; a probe is already in flight")
                self._probe_in_flight = True

    def record_success(self) -> None:
        with self._lock:
            self.state = "closed"
            self.consecutive_failures = 0
            self._probe_in_flight = False

    def record_failure(self) -> None:
        with self._lock:
            self.consecutive_failures += 1
            if self.state == "half_open" or self.consecutive_failures >= self.threshold:
                self.state = "open"
                self._opened_until = self._clock() + self.cooldown
                self._probe_in_flight = False
                logger.error(f"{self.name} circuit OPEN for {self.cooldown:.0f}s after "
                             f"{self.consecutive_failures} consecutive failures")


_registry_lock = threading.Lock()
_breakers: Dict[str, CircuitBreaker] = {}
_semaphores: Dict[str, threading.Semaphore] = {}


def breaker_for(provider: str) -> CircuitBreaker:
    with _registry_lock:
        if provider not in _breakers:
            _breakers[provider] = CircuitBreaker(provider)
        return _breakers[provider]


def max_concurrency(provider: str) -> int:
    # Read via os.environ, not app.config: config.py is outside this phase's
    # file ownership. Move to Settings when the workers phase lands.
    raw = os.environ.get(f"AI_MAX_CONCURRENCY_{provider.upper()}", "")
    try:
        return max(1, int(raw)) if raw.strip() else DEFAULT_MAX_CONCURRENCY
    except ValueError:
        logger.warning(f"AI_MAX_CONCURRENCY_{provider.upper()}={raw!r} is not an int; using {DEFAULT_MAX_CONCURRENCY}")
        return DEFAULT_MAX_CONCURRENCY


def semaphore_for(provider: str) -> threading.Semaphore:
    with _registry_lock:
        if provider not in _semaphores:
            _semaphores[provider] = threading.Semaphore(max_concurrency(provider))
        return _semaphores[provider]


def reset_resilience_state() -> None:
    """Forget breakers and semaphores — for tests, which otherwise share one
    process and would trip a breaker with unrelated failures."""
    with _registry_lock:
        _breakers.clear()
        _semaphores.clear()


def _backoff_seconds(transient_failures: int) -> float:
    return RETRY_BASE_SECONDS * (2 ** (transient_failures - 1)) + random.uniform(0, RETRY_JITTER_SECONDS)


# ---------------------------------------------------------------------------
# The gateway loop, shared by both adapters
# ---------------------------------------------------------------------------

class _ProviderBase:
    name: str = ""

    def default_model(self) -> str:  # pragma: no cover — overridden
        raise NotImplementedError

    def _transport(self, messages: List[Dict[str, str]], *, schema: Dict[str, Any], tool_name: str,
                   model: str, max_tokens: int, temperature: float) -> Any:  # pragma: no cover
        raise NotImplementedError

    # -- public ----------------------------------------------------------

    def generate_structured(
        self, *, prompt: Prompt, schema: SchemaLike, input_text: str, stage: str,
        max_output_tokens: int, ceiling: Optional[int] = None,
        temperature: Optional[float] = None, call_id: Optional[str] = None,
        org_id: Optional[str] = None, model: Optional[str] = None,
        system_extra: str = "", messages: Optional[List[Dict[str, str]]] = None,
        max_retries: Optional[int] = None,
    ) -> Generation:
        """One structured generation with the gateway's full resilience.

        `messages` overrides the default [system=prompt.text+system_extra,
        user=input_text] shape for callers whose prompt is the user turn (the
        memory bubble) — the prompt is still what is versioned and hashed.
        `ceiling` bounds the truncation ladder; `max_retries` bounds
        transient retries (0 for latency-critical steps inside the STT path).
        """
        ctx = current_context()
        call_id = call_id or ctx.get("call_id")
        org_id = org_id or ctx.get("org_id")
        temp = EXTRACT_TEMPERATURE if temperature is None else float(temperature)
        retries = MAX_RETRIES if max_retries is None else max(0, int(max_retries))
        mdl = model or self.default_model()
        json_schema, schema_model = _schema_parts(schema)
        msgs = messages or [
            {"role": "system", "content": prompt.text + (system_extra or "")},
            {"role": "user", "content": input_text},
        ]
        budget = int(max_output_tokens)
        ladder_ceiling = max(budget, int(ceiling) if ceiling else budget * TOKEN_ESCALATION ** MAX_RETRIES)
        breaker = breaker_for(self.name)
        semaphore = semaphore_for(self.name)

        attempt = 0
        transient_failures = 0
        last_error: Optional[BaseException] = None
        while True:
            attempt += 1
            breaker.acquire()
            started = time.monotonic()
            try:
                with semaphore:
                    result = self._transport(msgs, schema=json_schema, tool_name=stage_tool_name(stage),
                                             model=mdl, max_tokens=budget, temperature=temp)
                latency_ms = int((time.monotonic() - started) * 1000)
                generation = self._to_generation(result, prompt=prompt, model=mdl, latency_ms=latency_ms,
                                                 attempt=attempt, budget=budget, temperature=temp,
                                                 schema_model=schema_model)
            except TruncatedError as e:
                # The model answered (just not completely) — the provider is
                # healthy, so this does not count against the breaker.
                latency_ms = int((time.monotonic() - started) * 1000)
                breaker.record_success()
                last_error = e
                self._record(prompt=prompt, stage=stage, model=mdl, call_id=call_id, org_id=org_id,
                             temperature=temp, budget=budget, attempt=attempt, latency_ms=latency_ms,
                             finish_reason="length", completion_tokens=e.completion_tokens or 0,
                             raw="", error=str(e))
                if budget >= ladder_ceiling:
                    logger.error(f"{stage} truncated at the {ladder_ceiling}-token ceiling "
                                 f"(call_id={call_id}); giving up rather than retrying identically")
                    break
                budget = min(budget * TOKEN_ESCALATION, ladder_ceiling)
                logger.warning(f"{stage} attempt {attempt} truncated at {e.max_tokens} tokens "
                               f"(call_id={call_id}); retrying with {budget}")
                continue
            except CircuitOpenError:
                raise
            except Exception as e:  # noqa: BLE001 — classified as transient; bounded by max_retries
                latency_ms = int((time.monotonic() - started) * 1000)
                breaker.record_failure()
                last_error = e
                transient_failures += 1
                self._record(prompt=prompt, stage=stage, model=mdl, call_id=call_id, org_id=org_id,
                             temperature=temp, budget=budget, attempt=attempt, latency_ms=latency_ms,
                             finish_reason="error", raw="", error=f"{type(e).__name__}: {e}")
                logger.warning(f"{stage} attempt {attempt} failed on {self.name} "
                               f"(call_id={call_id}): {str(e)[:120]}")
                if transient_failures > retries:
                    break
                time.sleep(_backoff_seconds(transient_failures))
                continue

            breaker.record_success()
            self._record(prompt=prompt, stage=stage, model=generation.model, call_id=call_id, org_id=org_id,
                         temperature=temp, budget=budget, attempt=attempt, latency_ms=latency_ms,
                         finish_reason="stop", prompt_tokens=generation.prompt_tokens,
                         completion_tokens=generation.completion_tokens,
                         thinking_tokens=generation.thinking_tokens, cost=generation.cost_inr,
                         raw=generation.raw, error=None)
            tracing.trace_generation(
                name=stage, model=generation.model, prompt_sha256=prompt.sha256,
                input_preview=input_text, output=generation.raw,
                usage={"input": generation.prompt_tokens, "output": generation.completion_tokens,
                       "total": generation.prompt_tokens + generation.completion_tokens + generation.thinking_tokens},
                metadata={"call_id": call_id, "org_id": org_id, "provider": self.name,
                          "prompt_version": prompt.version, "attempt": attempt},
            )
            return generation

        raise GatewayError(f"{stage} failed after retries: {last_error}")

    # -- helpers ---------------------------------------------------------

    def _to_generation(self, result: Any, *, prompt: Prompt, model: str, latency_ms: int, attempt: int,
                       budget: int, temperature: float, schema_model: Optional[Type[BaseModel]]) -> Generation:
        if result is None or not isinstance(result, dict):
            raise ValueError(f"{self.name} returned no structured payload ({type(result).__name__})")
        meta = result if isinstance(result, ExtractResult) else None
        raw = (meta.raw if meta and meta.raw else None) or json.dumps(dict(result), ensure_ascii=False)
        parsed: Any = schema_model.model_validate(dict(result)) if schema_model else dict(result)
        prompt_tokens = meta.prompt_tokens if meta else 0
        completion_tokens = meta.completion_tokens if meta else 0
        thinking_tokens = meta.thinking_tokens if meta else 0
        used_model = (meta.model if meta and meta.model else None) or model
        cost = cost_inr(used_model, prompt_tokens, completion_tokens, thinking_tokens)
        return Generation(
            parsed=parsed, raw=raw, model=used_model, provider=self.name,
            prompt_name=prompt.name, prompt_version=prompt.version, prompt_sha256=prompt.sha256,
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
            thinking_tokens=thinking_tokens, latency_ms=latency_ms, cost_inr=cost,
            finish_reason="stop", attempt=attempt, max_output_tokens=budget, temperature=temperature,
        )

    def _record(self, *, prompt: Prompt, stage: str, model: str, call_id: Optional[str],
                org_id: Optional[str], temperature: float, budget: int, attempt: int, latency_ms: int,
                finish_reason: FinishReason, raw: str, error: Optional[str],
                prompt_tokens: int = 0, completion_tokens: int = 0, thinking_tokens: int = 0,
                cost: Optional[Decimal] = None) -> None:
        cost = cost if cost is not None else cost_inr(model, prompt_tokens, completion_tokens, thinking_tokens)
        logger.info(
            f"llm call_id={call_id} stage={stage} provider={self.name} model={model} "
            f"prompt={prompt.name}@{prompt.version} tokens={prompt_tokens}/{completion_tokens}/{thinking_tokens} "
            f"latency_ms={latency_ms} cost_inr={cost} finish_reason={finish_reason} attempt={attempt}"
        )
        ledger.record_generation({
            "org_id": org_id, "call_id": call_id, "stage": stage, "provider": self.name, "model": model,
            "prompt_name": prompt.name, "prompt_version": prompt.version, "prompt_sha256": prompt.sha256,
            "temperature": temperature, "max_output_tokens": budget,
            "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
            "thinking_tokens": thinking_tokens, "latency_ms": latency_ms, "cost_inr": cost,
            "finish_reason": finish_reason, "attempt": attempt, "raw_response": raw, "error": error,
        })


def _schema_parts(schema: SchemaLike) -> tuple[Dict[str, Any], Optional[Type[BaseModel]]]:
    if isinstance(schema, type) and issubclass(schema, BaseModel):
        return schema.model_json_schema(), schema
    if isinstance(schema, dict):
        return schema, None
    raise TypeError(f"schema must be a JSON-schema dict or a pydantic model, got {type(schema).__name__}")


# Stage → the tool/function name the transports advertise. The names are the
# ones the tests and logs have always used; the stage is the ledger vocabulary.
_STAGE_TOOL_NAMES = {
    "score": "record_analysis",
    "sentiment": "record_sentiment",
    "digest": "record_digest",
    "memory": "record_memory",
    "brief": "record_precall_brief",
    "role_classify": "identify_call_roles",
}


def stage_tool_name(stage: str) -> str:
    return _STAGE_TOOL_NAMES.get(stage, stage)


# ---------------------------------------------------------------------------
# Adapters
# ---------------------------------------------------------------------------

class SarvamProvider(_ProviderBase):
    name = "sarvam"

    def default_model(self) -> str:
        return settings.sarvam_chat_model

    def _transport(self, messages, *, schema, tool_name, model, max_tokens, temperature):
        # Looked up at call time so tests can stub `app.utils.sarvam.sarvam_extract`.
        from app.utils import sarvam as sarvam_mod
        return sarvam_mod.sarvam_extract(messages, schema=schema, tool_name=tool_name, model=model,
                                         max_tokens=max_tokens, temperature=temperature)


class GeminiProvider(_ProviderBase):
    name = "gemini"

    def default_model(self) -> str:
        return settings.gemini_model

    def _transport(self, messages, *, schema, tool_name, model, max_tokens, temperature):
        from app.utils import gemini as gemini_mod
        return gemini_mod.gemini_extract(messages, schema=schema, tool_name=tool_name, model=model,
                                         max_tokens=max_tokens, temperature=temperature)


_PROVIDERS: Dict[str, Type[_ProviderBase]] = {"sarvam": SarvamProvider, "gemini": GeminiProvider}
_instances: Dict[str, _ProviderBase] = {}


def get_provider(name: Optional[str] = None) -> Provider:
    """Registry lookup. `name=None` follows settings.reasoning_provider — the
    one switch that decides which brain scores calls, writes memory and
    briefs. Steps that must NOT follow that switch (role classification
    inside the STT path) name their provider explicitly."""
    key = (name or settings.reasoning_provider or "sarvam").strip().lower()
    cls = _PROVIDERS.get(key)
    if cls is None:
        raise ValueError(f"unknown reasoning provider {key!r}; expected one of {sorted(_PROVIDERS)}")
    with _registry_lock:
        if key not in _instances:
            _instances[key] = cls()
        return _instances[key]


def provider_names() -> List[str]:
    return sorted(_PROVIDERS)


__all__ = [
    "EXTRACT_TEMPERATURE", "MAX_RETRIES", "TOKEN_ESCALATION",
    "Prompt", "Generation", "ExtractResult", "Provider", "TruncatedError", "CircuitOpenError",
    "GatewayError", "CircuitBreaker", "SarvamProvider", "GeminiProvider",
    "get_provider", "provider_names", "load_prompt", "generation_context", "current_context",
    "breaker_for", "semaphore_for", "max_concurrency", "reset_resilience_state", "stage_tool_name",
]
