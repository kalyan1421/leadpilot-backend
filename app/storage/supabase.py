"""Supabase Storage backend — production. URLs: ``supabase://calls/{call_id}/audio.{ext}``.

The part after the scheme is the object key inside ``settings.supabase_storage_bucket``.
"""

from __future__ import annotations

import logging
import tempfile
from io import BytesIO
from typing import Any, BinaryIO, Optional

import httpx
from storage3.utils import StorageException

from app.config import settings
from app.storage.formats import extension_of
from app.storage.protocol import (
    AudioNotFound,
    Data,
    StorageError,
    StorageNotConfigured,
    UnsupportedScheme,
)

logger = logging.getLogger(__name__)

SCHEME = "supabase"
_PREFIX = f"{SCHEME}://"
_TRANSPORT_ERRORS = (StorageException, httpx.HTTPError)


def _is_not_found(exc: Exception) -> bool:
    """Supabase reports a missing object as 404, or 400 with code ``not_found``."""
    status = str(getattr(exc, "status", ""))
    code = str(getattr(exc, "code", "") or "").replace("_", "").lower()
    return status == "404" or "notfound" in code or "nosuchkey" in code


class SupabaseStorage:
    scheme = SCHEME
    is_remote = True

    def __init__(self, client: Any = None, bucket: Optional[str] = None) -> None:
        """``client`` is a ``supabase.Client`` (or a test double exposing
        ``.storage.from_(bucket)``); built lazily from settings when omitted."""
        self._client = client
        self.bucket_name = bucket or settings.supabase_storage_bucket

    @property
    def client(self) -> Any:
        if self._client is None:
            if not settings.supabase_url or not settings.supabase_service_role_key:
                raise StorageNotConfigured(
                    "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required for Supabase Storage"
                )
            from supabase import create_client

            self._client = create_client(settings.supabase_url, settings.supabase_service_role_key)
        return self._client

    def _bucket(self) -> Any:
        return self.client.storage.from_(self.bucket_name)

    @staticmethod
    def key_for(url: str) -> str:
        if not url.startswith(_PREFIX):
            raise UnsupportedScheme(url)
        return url[len(_PREFIX):]

    def url_for(self, call_id: str, ext: str) -> str:
        return f"{_PREFIX}calls/{call_id}/audio.{ext}"

    # -- Storage protocol -----------------------------------------------------

    def put(self, call_id: str, data: Data, *, ext: str, content_type: str) -> str:
        key = f"calls/{call_id}/audio.{ext}"
        payload = data if isinstance(data, bytes) else data.read()
        try:
            self._bucket().upload(
                path=key, file=payload, file_options={"content-type": content_type, "upsert": "true"}
            )
        except _TRANSPORT_ERRORS as exc:
            raise StorageError(f"upload of {key} failed: {exc}") from exc
        url = f"{_PREFIX}{key}"
        logger.info("Uploaded audio for call %s to Supabase Storage: %s", call_id, url)
        return url

    def _download(self, url: str) -> bytes:
        key = self.key_for(url)
        try:
            return self._bucket().download(key)
        except _TRANSPORT_ERRORS as exc:
            if _is_not_found(exc):
                raise AudioNotFound(url) from exc
            raise StorageError(f"download of {key} failed: {exc}") from exc

    def open(self, url: str) -> BinaryIO:
        return BytesIO(self._download(url))

    def resolve_to_path(self, url: str) -> str:
        """Downloads to a ``NamedTemporaryFile(delete=False)``; the caller unlinks it."""
        data = self._download(url)
        with tempfile.NamedTemporaryFile(delete=False, suffix=f".{extension_of(url)}") as tmp:
            tmp.write(data)
            return tmp.name

    def signed_url(self, url: str, expires_seconds: int = 600) -> Optional[str]:
        key = self.key_for(url)
        try:
            res = self._bucket().create_signed_url(key, expires_seconds)
        except (StorageNotConfigured, *_TRANSPORT_ERRORS) as exc:
            logger.warning("Could not sign %s: %s", url, exc)
            return None
        signed = res.get("signedURL") or res.get("signedUrl") if isinstance(res, dict) else None
        if not signed:
            logger.warning("Supabase returned no signed URL for %s: %r", url, res)
        return signed or None

    def delete(self, url: str) -> None:
        key = self.key_for(url)
        try:
            self._bucket().remove([key])
        except _TRANSPORT_ERRORS as exc:
            if not _is_not_found(exc):
                raise StorageError(f"delete of {key} failed: {exc}") from exc

    def exists(self, url: str) -> bool:
        try:
            key = self.key_for(url)
        except UnsupportedScheme:
            return False
        parent, _, name = key.rpartition("/")
        return any(entry.get("name") == name for entry in self._list(parent))

    def find(self, call_id: str) -> Optional[str]:
        parent = f"calls/{call_id}"
        for entry in self._list(parent):
            name = entry.get("name", "")
            if name.startswith("audio."):
                return f"{_PREFIX}{parent}/{name}"
        return None

    def _list(self, parent: str) -> list:
        try:
            return self._bucket().list(parent) or []
        except _TRANSPORT_ERRORS as exc:
            raise StorageError(f"list of {parent} failed: {exc}") from exc
