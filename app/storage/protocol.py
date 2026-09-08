"""The ``Storage`` protocol every audio backend implements, plus its errors.

URLs are opaque strings carrying a scheme (``local://``, ``supabase://``) so a
database row says where its bytes live independently of the server's
configured ``STORAGE_MODE``. Dispatch on the scheme happens in
:func:`app.storage.resolve`, never in a router.
"""

from __future__ import annotations

from typing import BinaryIO, Optional, Protocol, Union, runtime_checkable

Data = Union[bytes, BinaryIO]


class StorageError(Exception):
    """Base class for every storage failure."""


class AudioNotFound(StorageError):
    """The URL is well-formed but nothing is stored there."""


class UnsupportedScheme(StorageError):
    """No backend understands this URL."""


class StorageBackendRemoved(UnsupportedScheme):
    """The URL or ``STORAGE_MODE`` names a backend that no longer exists (S3)."""


class StorageNotConfigured(StorageError):
    """The backend exists but this server lacks the settings to reach it."""


@runtime_checkable
class Storage(Protocol):
    """One audio object per call, addressed by a scheme-qualified URL."""

    #: URL scheme this backend owns (``local`` -> ``local://...``).
    scheme: str
    #: True when ``resolve_to_path`` hands back a temporary copy the caller must unlink.
    is_remote: bool

    def put(self, call_id: str, data: Data, *, ext: str, content_type: str) -> str:
        """Store ``data`` as this call's audio; return its storage URL."""

    def open(self, url: str) -> BinaryIO:
        """A readable binary stream of the object. Raises ``AudioNotFound``."""

    def resolve_to_path(self, url: str) -> str:
        """A local filesystem path for the object.

        Local backends return the durable file (do not delete it). Remote
        backends download to a temp file the caller owns and must unlink —
        use :func:`app.storage.resolved_path` to get that handled for you.
        """

    def signed_url(self, url: str, expires_seconds: int = 600) -> Optional[str]:
        """A short-lived URL a client can fetch directly, or None if unsupported/unavailable."""

    def delete(self, url: str) -> None:
        """Remove the object. Deleting something absent is not an error."""

    def exists(self, url: str) -> bool:
        ...

    def find(self, call_id: str) -> Optional[str]:
        """The storage URL of this call's audio, or None if none is stored."""
