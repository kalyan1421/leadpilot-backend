"""One row in `llm_generations` per model call (including failed attempts).

The write runs on a short-lived session of its own and can never break the
caller: an analysis must not fail because the ledger did. `AI_LEDGER_ENABLED=0`
turns it off (the test suite does this by default so unit tests never reach a
real database; the ledger tests re-enable it against the in-memory DB).
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any, Dict

logger = logging.getLogger(__name__)

# Generations run on worker threads (scoring and sentiment in parallel), so
# rows arrive concurrently. One INSERT is milliseconds; serialising them costs
# nothing and keeps a single-connection backend (the test suite's in-memory
# SQLite on a StaticPool) from being used from two threads at once.
_write_lock = threading.Lock()


def enabled() -> bool:
    return os.environ.get("AI_LEDGER_ENABLED", "1").strip() not in ("0", "false", "no")


def record_generation(row: Dict[str, Any]) -> bool:
    """INSERT one ledger row. Returns True when the row was committed."""
    if not enabled():
        return False
    # Resolved at call time, not import time: the test suite swaps
    # app.database.SessionLocal for an in-memory engine per test.
    import app.database as app_database
    from app.models_llm import LlmGeneration

    with _write_lock:
        db = None
        try:
            db = app_database.SessionLocal()
            db.add(LlmGeneration(**row))
            db.commit()
            return True
        except Exception as e:  # noqa: BLE001 — a ledger failure must never fail the caller
            logger.warning(f"llm ledger write failed (stage={row.get('stage')} call_id={row.get('call_id')}): "
                           f"{str(e)[:160]}")
            if db is not None:
                try:
                    db.rollback()
                except Exception:  # noqa: BLE001
                    logger.debug("llm ledger rollback failed", exc_info=True)
            return False
        finally:
            if db is not None:
                db.close()
