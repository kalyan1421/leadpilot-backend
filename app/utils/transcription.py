"""
Transcription — **Sarvam batch STT + speaker diarization** (saaras:v3), the sole provider.

Output contract (what the rest of the pipeline expects):
    { "turns": [ {"role": "AGENT|USER", "content": "...", "timestamp": "MM:SS"} ],
      "full_text": "...", "language": "te", "quality": "ok|low|failed" }

3-key rotation + the batch-job orchestration live in app/utils/sarvam.py, so this is just
the thin boundary the rest of the system sits behind.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Protocol

from app.config import settings

logger = logging.getLogger(__name__)


class Transcriber(Protocol):
    def transcribe(self, audio_path: str, language: str | None = None) -> Dict[str, Any]: ...


class SarvamTranscriber:
    """Original-language STT + diarization for the saved transcript.

    English is intentionally not generated here. It is requested lazily from
    the translation endpoint only when the user taps ``View English``.
    """

    #: The only mode that would DESTROY the canonical transcript: it replaces the
    #: spoken Indic text with an English translation. Every other Saaras mode
    #: (transcribe / codemix / verbatim / translit) keeps what was actually said.
    _FORBIDDEN_MODE = "translate"
    _FALLBACK_MODE = "codemix"

    @classmethod
    def _mode(cls) -> str:
        """Honour SARVAM_STT_MODE, except the one value that would lose the original language.

        This used to be hardcoded to "transcribe" to stop a deployment-level
        SARVAM_STT_MODE=translate from replacing Telugu with English — a real
        risk, but the guard was far too broad: it silently ignored the setting
        entirely, so `codemix` could never be switched on no matter what the
        environment said. Measured 2026-09-07, that mattered: in `transcribe`
        mode Saaras writes English words phonetically in Telugu script
        ("పర్సోనిక్ సెంటర్" for the client's own business name "Personics
        Center", "అపాయింట్మెంట్" for "appointment"), which is unreadable for a
        founder and forces the analysis LLM to decode business terms through a
        Telugu spelling. `codemix` writes each language in its own script and
        leaves the Telugu untouched.
        """
        mode = (settings.sarvam_stt_mode or cls._FALLBACK_MODE).strip().lower()
        if mode == cls._FORBIDDEN_MODE:
            logger.warning(
                "SARVAM_STT_MODE=translate would replace the spoken language with English "
                "in the stored transcript; using %r instead. English is available on demand "
                "via the translation endpoint.", cls._FALLBACK_MODE,
            )
            return cls._FALLBACK_MODE
        return mode

    def transcribe(self, audio_path: str, language: str | None = None) -> Dict[str, Any]:
        from app.utils.sarvam import transcribe_file
        # 'unknown' lets Sarvam auto-detect Hindi / Telugu / English etc.
        lang_code = "unknown" if not language else (f"{language}-IN" if "-" not in language else language)
        try:
            return transcribe_file(
                audio_path,
                mode=self._mode(),
                with_diarization=True,
                num_speakers=2,
                language_code=lang_code,
            )
        except Exception as e:
            logger.error(f"Sarvam transcription failed for {audio_path}: {e}", exc_info=True)
            return {"turns": [], "full_text": "", "language": language or "unknown", "quality": "failed", "error": str(e)}


def get_transcriber() -> Transcriber:
    return SarvamTranscriber()


def transcribe_audio(audio_path: str, language: str | None = None) -> Dict[str, Any]:
    return get_transcriber().transcribe(audio_path, language=language)
