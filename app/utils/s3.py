"""DEPRECATED shim. The S3 backend (``S3Manager``) was deleted in the Phase 4
storage refactor (2026-09-08) — see git history for the old implementation.

Only ``get_storage_manager`` / ``s3_manager`` survive, re-exported from
``app.storage.legacy`` so ``app/api/calls.py`` and ``scripts/`` keep running.
New code: ``from app.storage import get_storage, resolve``."""

from app.storage.legacy import LegacyManager, get_storage_manager  # noqa: F401
from app.storage.protocol import StorageBackendRemoved

__all__ = ["get_storage_manager"]  # s3_manager is served lazily by __getattr__


def __getattr__(name: str) -> LegacyManager:
    if name == "s3_manager":
        return get_storage_manager()  # lazy: the old module built a client at import time
    if name == "S3Manager":
        raise StorageBackendRemoved(
            "S3Manager was removed in the Phase 4 storage refactor; see git history for app/utils/s3.py"
        )
    raise AttributeError(name)
