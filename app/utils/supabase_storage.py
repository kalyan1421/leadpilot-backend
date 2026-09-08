"""DEPRECATED shim — import from ``app.storage`` (new API) or
``app.storage.legacy`` (this surface). Kept so existing import sites keep
working during the Phase 4 storage refactor; delete once they have moved."""

from typing import Optional

from app.config import settings
from app.storage.legacy import SupabaseStorageManager, get_storage_manager  # noqa: F401
from app.storage.supabase import SupabaseStorage  # noqa: F401

__all__ = ["SupabaseStorage", "SupabaseStorageManager"]  # supabase_storage_manager: lazy via __getattr__


def __getattr__(name: str) -> Optional[SupabaseStorageManager]:
    # Lazy: the old module built a real client at import time.
    if name == "supabase_storage_manager":
        return get_storage_manager() if settings.storage_mode == "supabase" else None  # type: ignore[return-value]
    raise AttributeError(name)
