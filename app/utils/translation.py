"""
Translation layer — powers the Transcript "View English" toggle.

Provider: **Sarvam Mayura / Sarvam-Translate** (sole provider; key rotation in
app/utils/sarvam.py). The transcript is stored in the original language; the
app shows a one-tap English translation.

Phase 5 (architecture audit finding A7) changed HOW, not WHAT:

  * language is detected PER TURN by majority script, not by the first Indic
    character in the whole transcript — a code-mixed Telugu call used to be
    typed `te` and its English turns were sent to the translator as Telugu;
  * turns already in the target language are copied through, never sent;
  * the remaining turns are translated concurrently (TRANSLATE_WORKERS), so a
    99-turn call is a few round-trips wide instead of 99 deep;
  * the result is persisted ONCE to `AudioCall.transcript_en`
    (`ensure_transcript_en`, run by app.workers.tasks_ai.persist_translation
    after analysis) and `translate_turns(..., cached=call.transcript_en)` is a
    cache hit for the endpoint — the toggle stops re-billing on every tap.

`transcript_en` stores only what the translation adds (per-turn `lang` and
`content_translated`, keyed by turn index) plus a fingerprint of the source
turns, so a later fix to speaker roles does not stale it and the live turns
are always what gets rendered.
"""

from __future__ import annotations

import hashlib
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Protocol, Sequence

from app.config import settings  # noqa: F401  (kept for parity / future config)

logger = logging.getLogger(__name__)

# Languages we expect from Indian telecalling (ISO-ish codes used in the app)
SUPPORTED_LANGS = {"hi": "Hindi", "te": "Telugu", "ta": "Tamil", "kn": "Kannada", "en": "English"}

# Unicode blocks per script. Latin letters count as English; anything else
# (digits, punctuation, emoji) is ignored by the detector.
_SCRIPT_BLOCKS: Dict[str, tuple[int, int]] = {
    "hi": (0x0900, 0x097F),   # Devanagari (Hindi/Marathi)
    "te": (0x0C00, 0x0C7F),   # Telugu
    "ta": (0x0B80, 0x0BFF),   # Tamil
    "kn": (0x0C80, 0x0CFF),   # Kannada
}

# Concurrent per-turn translation calls. Mayura is a plain HTTP API with no
# batching; four in flight is well under its rate limit and turns a long
# call's ~100 serial round-trips into ~25 batches.
TRANSLATE_WORKERS = 4

# Version of the `transcript_en` document shape; bump if the shape changes so
# ensure_transcript_en re-translates old rows instead of misreading them.
TRANSCRIPT_EN_VERSION = 1


class Translator(Protocol):
    def translate(self, text: str, source_lang: str, target_lang: str = "en") -> str: ...


class SarvamTranslator:
    """Dedicated Sarvam Indic translator; fails open to the original text."""

    def translate(self, text: str, source_lang: str, target_lang: str = "en") -> str:
        if not text.strip():
            return text
        from app.utils.sarvam import sarvam_translate_text
        src = _provider_language_code(source_lang, allow_auto=True)
        tgt = _provider_language_code(target_lang)
        try:
            translated = [
                sarvam_translate_text(
                    chunk,
                    source_language_code=src,
                    target_language_code=tgt,
                )
                for chunk in _translation_chunks(text)
            ]
            out = " ".join(part for part in translated if part).strip()
            return out or text
        except Exception as e:  # noqa: BLE001 — provider error: show the original rather than nothing
            logger.error(f"Sarvam translation failed ({src}->{tgt}): {e}")
            return text


def get_translator() -> Translator:
    return SarvamTranslator()


# ---------------------------------------------------------------------------
# Language detection — majority script
# ---------------------------------------------------------------------------

def script_counts(text: str) -> Dict[str, int]:
    """How many written characters of `text` fall in each script ("en" =
    Latin letters). Indic blocks count every codepoint in the block: vowel
    signs and virama are combining marks (`isalpha()` is False for them) but
    they are half the glyphs of a Telugu word, and skipping them made Indic
    text lose to Latin on a near-tie."""
    counts: Dict[str, int] = {code: 0 for code in (*_SCRIPT_BLOCKS, "en")}
    for ch in text or "":
        code = ord(ch)
        for lang, (lo, hi) in _SCRIPT_BLOCKS.items():
            if lo <= code <= hi:
                if not ch.isspace():
                    counts[lang] += 1
                break
        else:
            if code < 0x0250 and ch.isalpha():   # Basic Latin + Latin-1 + Latin Extended-A
                counts["en"] += 1
    return counts


def detect_turn_language(text: str) -> str:
    """The language of ONE turn: the script most of its letters are in, `en`
    when Latin wins or nothing is written in a known script. A Telugu turn
    with an English brand name inside is Telugu; an English turn with one
    Telugu word is English. Ties go to the Indic script (it is the one that
    needs translating)."""
    counts = script_counts(text)
    indic = max(_SCRIPT_BLOCKS, key=lambda lang: counts[lang])
    if counts[indic] == 0:
        return "en"
    return indic if counts[indic] >= counts["en"] else "en"


def detect_language(text: str) -> str:
    """Language guess for a block of text (a transcript sample, a summary
    string) — the same majority rule as detect_turn_language. Used to decide
    whether 'View English' is needed at all."""
    return detect_turn_language(text)


def transcript_source_language(transcript: Dict[str, Any], *, sample_turns: int = 5) -> str:
    """What STT said the call was in when that is a language we support,
    else a majority-script guess over the first few turns."""
    stored = (transcript.get("language") or "").split("-")[0].lower()
    if stored in SUPPORTED_LANGS and stored != "unknown":
        return stored
    turns = transcript.get("turns") or []
    return detect_language(" ".join((t.get("content") or "") for t in turns[:sample_turns]))


# ---------------------------------------------------------------------------
# Provider plumbing
# ---------------------------------------------------------------------------

def _provider_language_code(language: str, *, allow_auto: bool = False) -> str:
    """Normalise app/ASR language tags to Sarvam's translation API codes."""
    raw = (language or "").strip()
    if allow_auto and raw in ("", "unknown", "auto"):
        return "auto"
    base = raw.split("-")[0].lower()
    return f"{base or 'en'}-IN"


def _translation_chunks(text: str, max_chars: int = 950) -> List[str]:
    """Split long text under Mayura's 1,000-character request limit."""
    remaining = text.strip()
    chunks: List[str] = []
    while len(remaining) > max_chars:
        window = remaining[: max_chars + 1]
        cut = max(window.rfind(mark) for mark in ("\n", ".", "?", "!", " "))
        if cut < max_chars // 2:
            cut = max_chars
        chunks.append(remaining[:cut].strip())
        remaining = remaining[cut:].strip()
    if remaining:
        chunks.append(remaining)
    return chunks


def _translate_many(items: Sequence[tuple[str, str]], target_lang: str, *,
                    max_workers: int = TRANSLATE_WORKERS) -> List[str]:
    """Translate (text, source_lang) pairs concurrently, order preserved. The
    translator fails open per item, so one bad turn never blanks the rest."""
    if not items:
        return []
    translator = get_translator()
    workers = max(1, min(max_workers, len(items)))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return list(ex.map(lambda it: translator.translate(it[0], it[1], target_lang), items))


# ---------------------------------------------------------------------------
# The persisted translation document
# ---------------------------------------------------------------------------

def transcript_fingerprint(turns: Sequence[Dict[str, Any]]) -> str:
    """Identity of the SOURCE text: turn contents only, so a speaker-role
    correction (which rewrites `role`, not `content`) keeps the cache valid."""
    joined = "\x1f".join((t.get("content") or "") for t in turns)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def cache_matches(cached: Optional[Dict[str, Any]], turns: Sequence[Dict[str, Any]],
                  target_lang: str = "en") -> bool:
    """True when `cached` (an AudioCall.transcript_en document) is a
    translation of exactly these turns into `target_lang`."""
    if not isinstance(cached, dict) or cached.get("version") != TRANSCRIPT_EN_VERSION:
        return False
    if cached.get("target_lang") != target_lang:
        return False
    entries = cached.get("turns")
    if not isinstance(entries, list) or len(entries) != len(turns):
        return False
    return cached.get("source_sha256") == transcript_fingerprint(turns)


def apply_cached(turns: Sequence[Dict[str, Any]], cached: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Merge a cached document onto the LIVE turns (roles, timestamps and
    speaker ids come from `turns`; only `lang` + `content_translated` come
    from the cache)."""
    out: List[Dict[str, Any]] = []
    for t, entry in zip(turns, cached.get("turns") or []):
        nt = dict(t)
        nt["lang"] = entry.get("lang") or detect_turn_language(t.get("content") or "")
        nt["content_translated"] = entry.get("content_translated") or (t.get("content") or "")
        out.append(nt)
    return out


def build_transcript_en(turns: Sequence[Dict[str, Any]], source_lang: str, target_lang: str = "en", *,
                        max_workers: int = TRANSLATE_WORKERS) -> Dict[str, Any]:
    """Translate the turns and return the document persisted to
    AudioCall.transcript_en. Turns already in `target_lang` (by per-turn
    detection) are copied through without a provider call."""
    translated = translate_turns(list(turns), source_lang, target_lang, max_workers=max_workers)
    return {
        "version": TRANSCRIPT_EN_VERSION,
        "source_lang": source_lang,
        "target_lang": target_lang,
        "source_sha256": transcript_fingerprint(turns),
        "turn_count": len(turns),
        "translated_at": datetime.now(timezone.utc).isoformat(),
        "turns": [{"turn": i + 1, "lang": t.get("lang"), "content_translated": t.get("content_translated")}
                  for i, t in enumerate(translated)],
    }


def ensure_transcript_en(db: Any, call: Any, *, target_lang: str = "en", force: bool = False,
                         max_workers: int = TRANSLATE_WORKERS) -> Optional[Dict[str, Any]]:
    """Persist-once translation for an AudioCall row. Returns the stored
    document, translating and committing only when there is none for the
    current transcript (or `force`). Idempotent: a second call for the same
    transcript is a read. None when the call has no turns to translate."""
    transcript = call.transcript if isinstance(call.transcript, dict) else {}
    turns = transcript.get("turns") or []
    if not turns:
        return None
    if not force and cache_matches(call.transcript_en, turns, target_lang):
        return call.transcript_en
    source_lang = transcript_source_language(transcript)
    doc = build_transcript_en(turns, source_lang, target_lang, max_workers=max_workers)
    call.transcript_en = doc
    db.commit()
    sent = sum(1 for t in doc["turns"] if t.get("lang") != target_lang)
    logger.info(f"translation: persisted transcript_en for {getattr(call, 'call_id', '?')} "
                f"({sent}/{len(turns)} turns translated, source={source_lang})")
    return doc


# ---------------------------------------------------------------------------
# Public entry points (signatures unchanged for the endpoints)
# ---------------------------------------------------------------------------

def translate_turns(turns: List[Dict[str, Any]], source_lang: str, target_lang: str = "en", *,
                    cached: Optional[Dict[str, Any]] = None,
                    max_workers: int = TRANSLATE_WORKERS) -> List[Dict[str, Any]]:
    """
    Translate each diarized turn with Sarvam's dedicated Indic translation API.
    Original content and speaker roles remain untouched so the app can toggle
    instantly without speaker/turn reassembly errors.

    `cached` — the call's persisted `transcript_en`; when it is a translation
    of exactly these turns, it is returned (merged onto the live turns) with
    no provider call. Otherwise each turn's language is detected by majority
    script: turns already in `target_lang` are copied through, the rest are
    translated concurrently from THEIR language (`source_lang` is the fallback
    when a turn's script is not one the detector knows).
    """
    if cached is not None and cache_matches(cached, turns, target_lang):
        return apply_cached(turns, cached)

    result: List[Dict[str, Any]] = []
    pending: List[tuple[int, str, str]] = []   # (index into result, text, source)
    for t in turns:
        nt = dict(t)
        original = t.get("content") or ""
        lang = detect_turn_language(original) if original.strip() else target_lang
        nt["lang"] = lang
        if lang == target_lang:
            nt["content_translated"] = original
        else:
            pending.append((len(result), original, lang if lang in SUPPORTED_LANGS else source_lang))
        result.append(nt)

    translations = _translate_many([(text, src) for _, text, src in pending], target_lang,
                                   max_workers=max_workers)
    for (idx, _, _), translated in zip(pending, translations):
        result[idx]["content_translated"] = translated
    return result


def translate_strings(strings: List[str], target_lang: str = "en", *,
                      max_workers: int = TRANSLATE_WORKERS) -> List[str]:
    """
    Translate a list of free-text UI strings to `target_lang`, index-aligned.
    Powers the Score / AI-Summary "View English" toggle. Strings already in
    the target language are left alone; the rest go concurrently. Fails open
    (returns originals on error).
    """
    pending = [(i, s, detect_language(s)) for i, s in enumerate(strings) if isinstance(s, str) and s.strip()]
    pending = [(i, s, lang) for i, s, lang in pending if lang != target_lang]
    result = list(strings)
    translations = _translate_many([(s, lang) for _, s, lang in pending], target_lang, max_workers=max_workers)
    for (i, _, _), translated in zip(pending, translations):
        result[i] = translated
    return result


def translate_text(text: str, source_lang: Optional[str] = None, target_lang: str = "en") -> str:
    src = source_lang or detect_language(text)
    return text if src == target_lang else get_translator().translate(text, src, target_lang)


__all__ = [
    "SUPPORTED_LANGS", "TRANSLATE_WORKERS", "TRANSCRIPT_EN_VERSION",
    "Translator", "SarvamTranslator", "get_translator",
    "script_counts", "detect_turn_language", "detect_language", "transcript_source_language",
    "transcript_fingerprint", "cache_matches", "apply_cached", "build_transcript_en", "ensure_transcript_en",
    "translate_turns", "translate_strings", "translate_text",
]
