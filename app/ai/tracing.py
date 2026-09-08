"""Optional Langfuse tracing — one generation span per model call.

Active only when LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are set AND the
`langfuse` package is importable (it is an optional dependency, see
requirements.txt). Otherwise every function here is a no-op, so the gateway
can call `trace_generation` unconditionally.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_client: Any = None
_client_resolved = False
_warned = False


def configured() -> bool:
    return bool(os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY"))


def _get_client() -> Any:
    global _client, _client_resolved, _warned
    if _client_resolved:
        return _client
    _client_resolved = True
    if not configured():
        return None
    try:
        from langfuse import Langfuse  # type: ignore[import-not-found]
        _client = Langfuse()
    except Exception as e:  # noqa: BLE001 — optional integration; never fatal
        if not _warned:
            _warned = True
            logger.warning(f"LANGFUSE_* keys are set but the langfuse client could not start: {str(e)[:120]}")
        _client = None
    return _client


def reset_for_tests() -> None:
    global _client, _client_resolved, _warned
    _client, _client_resolved, _warned = None, False, False


def trace_generation(*, name: str, model: str, prompt_sha256: str, input_preview: str,
                     output: str, usage: Dict[str, int], metadata: Dict[str, Any],
                     level: str = "DEFAULT", status_message: Optional[str] = None) -> None:
    client = _get_client()
    if client is None:
        return
    payload = dict(
        name=name, model=model,
        input={"prompt_sha256": prompt_sha256, "input_preview": input_preview[:500]},
        output=output, metadata=metadata, level=level, status_message=status_message,
    )
    try:
        if hasattr(client, "start_generation"):          # langfuse v3 SDK
            gen = client.start_generation(**payload)
            gen.update(usage_details=usage)
            gen.end()
        else:                                            # langfuse v2 SDK
            client.generation(usage=usage, **payload)
    except Exception as e:  # noqa: BLE001 — tracing is best-effort
        logger.warning(f"langfuse trace failed for {name}: {str(e)[:120]}")
