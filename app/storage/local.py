"""Filesystem backend — dev and tests. URLs: ``local://{call_id}/audio.{ext}``.

Objects live under ``{storage_path}/calls/{call_id}/audio.{ext}``. Rows that
predate the scheme hold a bare absolute path; ``open``/``resolve_to_path``
accept those too so old recordings keep playing.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
from typing import BinaryIO, Optional

from app.config import settings
from app.storage.protocol import AudioNotFound, Data, UnsupportedScheme

logger = logging.getLogger(__name__)

SCHEME = "local"
_PREFIX = f"{SCHEME}://"
_SAFE_EXT = re.compile(r"[a-z0-9]{1,5}")


class LocalStorage:
    scheme = SCHEME
    is_remote = False

    def __init__(self, root: Optional[str] = None) -> None:
        # Mutable on purpose: tests redirect it to a tmp dir per test.
        self.storage_path = os.path.abspath(root or settings.local_storage_path)

    # -- paths ---------------------------------------------------------------

    @property
    def _root(self) -> str:
        return os.path.abspath(self.storage_path)

    def _guard(self, path: str) -> str:
        """Refuse any path that escapes ``storage_path`` (traversal via call_id)."""
        root = self._root
        if os.path.commonpath([path, root]) != root:
            raise ValueError(f"path resolves outside storage_path: {path!r}")
        return path

    def call_dir(self, call_id: str) -> str:
        return self._guard(os.path.abspath(os.path.join(self._root, "calls", call_id)))

    def path_for(self, url: str) -> str:
        """Filesystem path for a ``local://`` URL or a legacy bare absolute path."""
        if url.startswith(_PREFIX):
            rel = url[len(_PREFIX):]
            return self._guard(os.path.abspath(os.path.join(self._root, "calls", rel)))
        if os.path.isabs(url):
            return url
        raise UnsupportedScheme(url)

    def url_for(self, call_id: str, ext: str) -> str:
        return f"{_PREFIX}{call_id}/audio.{ext}"

    # -- Storage protocol -----------------------------------------------------

    def put(self, call_id: str, data: Data, *, ext: str, content_type: str) -> str:
        if not _SAFE_EXT.fullmatch(ext):
            raise ValueError(f"unsafe audio extension: {ext!r}")
        call_dir = self.call_dir(call_id)
        os.makedirs(call_dir, exist_ok=True)
        dest = os.path.join(call_dir, f"audio.{ext}")
        with open(dest, "wb") as out:
            if isinstance(data, bytes):
                out.write(data)
            else:
                shutil.copyfileobj(data, out)
        logger.info("Saved audio for call %s to %s", call_id, dest)
        return self.url_for(call_id, ext)

    def open(self, url: str) -> BinaryIO:
        path = self.path_for(url)
        try:
            return open(path, "rb")
        except FileNotFoundError as exc:
            raise AudioNotFound(url) from exc

    def resolve_to_path(self, url: str) -> str:
        path = self.path_for(url)
        if not os.path.isfile(path):
            raise AudioNotFound(url)
        return path

    def signed_url(self, url: str, expires_seconds: int = 600) -> Optional[str]:
        return None

    def delete(self, url: str) -> None:
        try:
            os.remove(self.path_for(url))
        except FileNotFoundError:
            return

    def exists(self, url: str) -> bool:
        try:
            return os.path.isfile(self.path_for(url))
        except (UnsupportedScheme, ValueError):
            return False

    def find(self, call_id: str) -> Optional[str]:
        try:
            names = os.listdir(self.call_dir(call_id))
        except (FileNotFoundError, ValueError):
            return None
        for name in sorted(names):
            if name.startswith("audio."):
                return f"{_PREFIX}{call_id}/{name}"
        return None
