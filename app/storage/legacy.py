"""Pre-Phase-4 manager API, kept so the upload/pipeline code and scripts run
unchanged: ``save_audio_file``, ``get_audio_file_path``, ``download_audio_file``…

Everything here is a thin adapter over the ``Storage`` protocol. New code
should use :mod:`app.storage` directly; delete this module once
``app/api/calls.py`` (``upload_recording``, ``_process_uploaded_recording``)
and ``scripts/`` have switched.
"""

from __future__ import annotations

import logging
import os
import tempfile
from io import BytesIO
from typing import BinaryIO, Dict, Optional

from app.storage import backend_for_scheme, get_storage
from app.storage.formats import content_type_for, detect_audio_format_from_file
from app.storage.local import LocalStorage
from app.storage.protocol import Storage, StorageError, UnsupportedScheme
from app.storage.supabase import SupabaseStorage

logger = logging.getLogger(__name__)

# The old managers returned None instead of raising; callers (`upload_recording`,
# scripts) still check for None, so these adapters swallow the storage errors
# they can name and log them.
_SWALLOWED = (StorageError, OSError, ValueError)


class LegacyManager:
    """Old duck-typed manager surface over a ``Storage`` backend."""

    def __init__(self, core: Storage) -> None:
        self.core = core

    @property
    def bucket_name(self) -> str:
        return getattr(self.core, "bucket_name", self.core.scheme)

    def _url_from_key(self, key: str) -> str:
        raise NotImplementedError

    def _url_of(self, key_or_url: str) -> str:
        return key_or_url if "://" in key_or_url else self._url_from_key(key_or_url)

    def save_audio_file(self, source_path: str, call_id: str) -> Optional[str]:
        if not os.path.exists(source_path):
            logger.error("Source audio file not found: %s", source_path)
            return None
        try:
            ext = detect_audio_format_from_file(source_path)
            with open(source_path, "rb") as fh:
                return self.core.put(call_id, fh, ext=ext, content_type=content_type_for(ext))
        except _SWALLOWED as exc:
            logger.error("Error saving audio file for call %s: %s", call_id, exc)
            return None

    def download_and_upload_audio(
        self, audio_url: str, call_id: str, file_extension: Optional[str] = None
    ) -> Optional[str]:
        if os.path.exists(audio_url):
            return self.save_audio_file(audio_url, call_id)
        if audio_url.startswith(f"{self.core.scheme}://"):
            return audio_url
        import requests

        try:
            response = requests.get(audio_url, stream=True, timeout=30)
            response.raise_for_status()
            with tempfile.NamedTemporaryFile(delete=False, suffix=f".{file_extension or 'mp3'}") as tmp:
                for chunk in response.iter_content(chunk_size=8192):
                    tmp.write(chunk)
        except (requests.RequestException, OSError) as exc:
            logger.error("Error downloading audio for call %s from %s: %s", call_id, audio_url, exc)
            return None
        try:
            return self.save_audio_file(tmp.name, call_id)
        finally:
            os.unlink(tmp.name)

    def get_audio_file_path(self, call_id: str) -> Optional[str]:
        """Local path of the call's audio. For a remote backend this is a temp
        copy the caller must unlink (see ``Storage.resolve_to_path``)."""
        try:
            url = self.core.find(call_id)
            return self.core.resolve_to_path(url) if url else None
        except _SWALLOWED as exc:
            logger.error("Error resolving audio path for call %s: %s", call_id, exc)
            return None

    def download_audio_file(self, key_or_url: str) -> Optional[BinaryIO]:
        try:
            with self.core.open(self._url_of(key_or_url)) as fh:
                return BytesIO(fh.read())
        except _SWALLOWED as exc:
            logger.error("Error reading audio %s: %s", key_or_url, exc)
            return None

    def file_exists(self, key_or_url: str) -> bool:
        try:
            return self.core.exists(self._url_of(key_or_url))
        except _SWALLOWED:
            return False

    def extract_s3_key_from_url(self, url: str) -> Optional[str]:
        raise NotImplementedError

    @staticmethod
    def _get_content_type(file_extension: str) -> str:
        return content_type_for(file_extension)

    @staticmethod
    def _detect_audio_format(file_path: str) -> str:
        return detect_audio_format_from_file(file_path)

    _detect_audio_format_from_headers = _detect_audio_format


class LocalStorageManager(LegacyManager):
    core: LocalStorage

    def __init__(self, core: Optional[LocalStorage] = None) -> None:
        super().__init__(core or LocalStorage())

    @property
    def storage_path(self) -> str:
        return self.core.storage_path

    @storage_path.setter
    def storage_path(self, value: str) -> None:
        self.core.storage_path = value

    def _url_from_key(self, key: str) -> str:
        if os.path.isabs(key):
            return key
        rel = key[len("calls/"):] if key.startswith("calls/") else key
        return f"local://{rel}"

    def extract_s3_key_from_url(self, url: str) -> Optional[str]:
        return f"calls/{url[len('local://'):]}" if url.startswith("local://") else url


class SupabaseStorageManager(LegacyManager):
    core: SupabaseStorage

    def __init__(self, core: Optional[SupabaseStorage] = None) -> None:
        super().__init__(core or SupabaseStorage())
        self.core.client  # fail here, as the old constructor did, when unconfigured

    @property
    def client(self):
        return self.core.client

    def _url_from_key(self, key: str) -> str:
        return f"supabase://{key}"

    def extract_s3_key_from_url(self, url: str) -> Optional[str]:
        return url[len("supabase://"):] if url and url.startswith("supabase://") else url


_MANAGER_TYPES = {"local": LocalStorageManager, "supabase": SupabaseStorageManager}
_managers: Dict[str, LegacyManager] = {}


def manager_for(core: Storage) -> LegacyManager:
    """The one legacy manager wrapping a given backend instance."""
    if core.scheme not in _managers:
        try:
            _managers[core.scheme] = _MANAGER_TYPES[core.scheme](core)
        except KeyError:
            raise UnsupportedScheme(core.scheme) from None
    return _managers[core.scheme]


def get_storage_manager() -> LegacyManager:
    """Old entry point: the manager for ``settings.storage_mode``."""
    return manager_for(get_storage())


#: Always constructed — cheap, and serving a ``local://`` row on a supabase
#: server needs it. Shares state with ``app.storage.backend_for_scheme("local")``.
local_storage_manager: LocalStorageManager = manager_for(backend_for_scheme("local"))  # type: ignore[assignment]
