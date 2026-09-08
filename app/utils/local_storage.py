"""DEPRECATED shim — import from ``app.storage`` (new API) or
``app.storage.legacy`` (this surface). Kept so existing import sites keep
working during the Phase 4 storage refactor; delete once they have moved."""

from app.storage.legacy import LocalStorageManager, local_storage_manager  # noqa: F401
from app.storage.local import LocalStorage  # noqa: F401

__all__ = ["LocalStorage", "LocalStorageManager", "local_storage_manager"]
