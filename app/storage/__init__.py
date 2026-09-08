"""Audio storage: one ``Storage`` protocol, a backend per URL scheme.

* :func:`get_storage` — the backend ``STORAGE_MODE`` selects, for *writing*.
* :func:`resolve` — the backend a stored URL belongs to, for *reading*. A row
  can carry a ``local://`` URL on a server running in ``supabase`` mode (it was
  recorded by someone running the backend locally against the shared DB), so
  reads never consult ``STORAGE_MODE``.

The S3 backend was removed in the Phase 4 storage refactor (2026-09-08); see
``git log -- app/utils/s3.py`` if it is ever needed again.
"""

from __future__ import annotations

import contextlib
import os
from dataclasses import dataclass
from typing import BinaryIO, Dict, Iterator, Optional

from app.config import settings
from app.storage.formats import content_type_for, detect_audio_format, extension_of
from app.storage.local import LocalStorage
from app.storage.protocol import (
    AudioNotFound,
    Storage,
    StorageBackendRemoved,
    StorageError,
    StorageNotConfigured,
    UnsupportedScheme,
)
from app.storage.supabase import SupabaseStorage

__all__ = [
    "AudioNotFound",
    "Resolved",
    "Storage",
    "StorageBackendRemoved",
    "StorageError",
    "StorageNotConfigured",
    "UnsupportedScheme",
    "backend_for_scheme",
    "content_type_for",
    "detect_audio_format",
    "get_storage",
    "resolve",
    "resolved_path",
]

_REMOVED_MESSAGE = (
    "The S3 storage backend was removed in the Phase 4 storage refactor "
    "(2026-09-08). Set STORAGE_MODE=supabase (production) or local (dev); "
    "the old implementation is in git history under app/utils/s3.py."
)

_SCHEMES = {"local": LocalStorage, "supabase": SupabaseStorage}
_backends: Dict[str, Storage] = {}


def backend_for_scheme(scheme: str) -> Storage:
    """The process-wide backend instance for a URL scheme / storage mode."""
    if scheme == "s3":
        raise StorageBackendRemoved(_REMOVED_MESSAGE)
    try:
        factory = _SCHEMES[scheme]
    except KeyError:
        raise UnsupportedScheme(f"unknown storage mode/scheme {scheme!r}") from None
    if scheme not in _backends:
        _backends[scheme] = factory()
    return _backends[scheme]


def get_storage() -> Storage:
    """The backend new recordings are written to (``settings.storage_mode``)."""
    return backend_for_scheme(settings.storage_mode)


def _scheme_of(url: str) -> str:
    if url.startswith("s3://") or (url.startswith("https://") and ".amazonaws.com/" in url):
        raise StorageBackendRemoved(f"{_REMOVED_MESSAGE} (URL: {url})")
    scheme, sep, _ = url.partition("://")
    if sep and scheme in _SCHEMES:
        return scheme
    if not sep and os.path.isabs(url):
        return "local"  # rows that predate the local:// scheme hold a bare path
    raise UnsupportedScheme(url)


@dataclass(frozen=True)
class Resolved:
    """A stored URL paired with the backend that owns it."""

    storage: Storage
    url: str

    @property
    def ext(self) -> str:
        return extension_of(self.url)

    @property
    def content_type(self) -> str:
        return content_type_for(self.ext)

    def open(self) -> BinaryIO:
        return self.storage.open(self.url)

    def resolve_to_path(self) -> str:
        return self.storage.resolve_to_path(self.url)

    def signed_url(self, expires_seconds: int = 600) -> Optional[str]:
        return self.storage.signed_url(self.url, expires_seconds)

    def exists(self) -> bool:
        return self.storage.exists(self.url)


def resolve(url: str) -> Resolved:
    """Dispatch a stored URL to its backend by scheme.

    Raises ``UnsupportedScheme`` (or its subclass ``StorageBackendRemoved`` for
    S3 forms) when nothing can serve it.
    """
    return Resolved(backend_for_scheme(_scheme_of(url)), url)


@contextlib.contextmanager
def resolved_path(url: str) -> Iterator[str]:
    """``with resolved_path(url) as path:`` — a local file for the object,
    deleted on exit when the backend had to download a temporary copy."""
    item = resolve(url)
    path = item.resolve_to_path()
    try:
        yield path
    finally:
        if item.storage.is_remote:
            with contextlib.suppress(FileNotFoundError):
                os.remove(path)


def validate_configuration() -> None:
    """Fail at boot, not at the first upload, when the configured backend is
    unreachable — otherwise every recording would be lost until someone
    noticed. Mirrors the import-time construction the old ``app.utils.s3`` did.
    ``s3`` is deliberately allowed through here so the removal error surfaces
    at first use with its full message (see ``backend_for_scheme``)."""
    if settings.storage_mode == "supabase" and not (
        settings.supabase_url and settings.supabase_service_role_key
    ):
        raise StorageNotConfigured(
            "STORAGE_MODE=supabase requires SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY"
        )


validate_configuration()
