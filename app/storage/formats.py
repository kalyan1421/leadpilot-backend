"""Audio container/codec detection from magic bytes.

Single source of truth. Before Phase 4 there were three drifted copies of
``_detect_audio_format_from_headers`` (local / supabase / s3); the S3 copy
checked the ISO-BMFF ``ftyp`` box at offset 0 instead of 4 and had no AMR/3GP
branch at all, so OEM-dialer recordings were mis-tagged as mp3.
"""

from __future__ import annotations

import os

#: Bytes needed to classify every format below (the ISO-BMFF check reads [8:12]).
HEADER_BYTES = 16

DEFAULT_FORMAT = "mp3"

KNOWN_EXTENSIONS = frozenset(
    {"mp3", "mpeg", "wav", "m4a", "mp4", "aac", "ogg", "opus", "flac", "amr", "3gp", "webm"}
)

_CONTENT_TYPES = {
    "mp3": "audio/mpeg",
    "mpeg": "audio/mpeg",
    "wav": "audio/wav",
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "aac": "audio/aac",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "flac": "audio/flac",
    "amr": "audio/amr",
    "3gp": "audio/3gpp",
    "webm": "audio/webm",
}


def detect_audio_format(header: bytes, *, default: str = DEFAULT_FORMAT) -> str:
    """Classify an audio file from its first bytes (``HEADER_BYTES`` is enough).

    Returns a file extension: ``mp3``, ``wav``, ``m4a``, ``3gp``, ``ogg``,
    ``flac``, ``amr``, ``webm`` or ``aac``; ``default`` when nothing matches.
    """
    if header.startswith(b"ID3") or header[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "mp3"
    if header.startswith(b"RIFF") and header[8:12] == b"WAVE":
        return "wav"
    if header[4:8] == b"ftyp":
        # ISO base media file: [size:4][b"ftyp"][major_brand:4]... — the box
        # type sits at offset 4. Xiaomi/Vivo/Oppo dialers write 3gpN/3g2N brands.
        major_brand = header[8:12]
        if major_brand.startswith((b"3gp", b"3g2")):
            return "3gp"
        return "m4a"
    if header.startswith(b"#!AMR"):
        return "amr"
    if header.startswith(b"OggS"):
        return "ogg"  # Vorbis and Opus share the Ogg container
    if header.startswith(b"fLaC"):
        return "flac"
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return "webm"  # EBML header (WebM / Matroska)
    if header[:2] in (b"\xff\xf1", b"\xff\xf9"):
        return "aac"  # ADTS frame sync
    return default


def detect_audio_format_from_file(path: str) -> str:
    """Sniff the header; fall back to a recognised extension, then ``mp3``."""
    with open(path, "rb") as fh:
        header = fh.read(HEADER_BYTES)
    detected = detect_audio_format(header, default="")
    if detected:
        return detected
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    return normalize_extension(ext) if ext in KNOWN_EXTENSIONS else DEFAULT_FORMAT


def normalize_extension(ext: str) -> str:
    """Map container aliases onto the extension we store under."""
    ext = ext.lower().lstrip(".")
    return "mp3" if ext == "mpeg" else ext


def extension_of(url_or_path: str) -> str:
    """Extension of the last path segment of a storage URL or path (``mp3`` if none)."""
    name = url_or_path.rsplit("/", 1)[-1]
    if "." not in name:
        return DEFAULT_FORMAT
    return normalize_extension(name.rsplit(".", 1)[-1])


def content_type_for(ext: str) -> str:
    return _CONTENT_TYPES.get(normalize_extension(ext), "audio/mpeg")
