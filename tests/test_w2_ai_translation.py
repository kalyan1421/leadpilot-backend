"""Translation in the pipeline (Phase 5, audit finding A7): per-turn
majority-script language detection, English turns never sent, concurrent
per-turn translation, persisted once to AudioCall.transcript_en, cache hit
for the endpoint, idempotent Celery task in eager mode."""

import threading
import uuid

import pytest

import app.utils.sarvam as sarvam
from app.db.tenancy import tenant
from app.models import AudioCall, Organization
from app.utils import translation
from app.utils.translation import (
    build_transcript_en,
    cache_matches,
    detect_language,
    detect_turn_language,
    ensure_transcript_en,
    translate_strings,
    translate_turns,
    transcript_fingerprint,
    transcript_source_language,
)
from app.workers.tasks_ai import TRANSLATE_QUEUE, persist_translation, persist_translation_for

TE_1 = "నమస్కారం సర్, Personiks నుండి మాట్లాడుతున్నాను"
TE_2 = "అవును, ధర ఎంత?"
HI_1 = "नमस्ते, क्या आप बात कर सकते हैं?"
EN_1 = "Yes, I can talk now."
EN_MIXED = "Sure, send me the brochure on WhatsApp, ధన్యవాదాలు"


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    (TE_1, "te"),                 # Telugu with an English brand name inside
    (EN_MIXED, "en"),             # English with one Telugu word
    (HI_1, "hi"),
    (EN_1, "en"),
    ("", "en"),
    ("1234 ... !!", "en"),        # nothing written in any script
    ("తెలుగు abcdef", "te"),       # a dead heat (6 vs 6) goes to the script that needs translating
])
def test_turn_language_is_the_majority_script(text, expected):
    assert detect_turn_language(text) == expected


def test_detect_language_no_longer_types_a_codemix_transcript_by_its_first_indic_character():
    sample = " ".join([EN_1, "Great, and the price?", "Tell me more about the packages", TE_2])
    assert detect_language(sample) == "en"


def test_transcript_source_language_prefers_what_stt_said():
    assert transcript_source_language({"language": "hi-IN", "turns": [{"content": TE_1}]}) == "hi"
    assert transcript_source_language({"language": "unknown", "turns": [{"content": TE_1}]}) == "te"
    assert transcript_source_language({"turns": [{"content": EN_1}]}) == "en"


# ---------------------------------------------------------------------------
# translate_turns
# ---------------------------------------------------------------------------

def _fake_translate(seen, *, table=None):
    table = table or {TE_1: "Hello sir, calling from Personiks", TE_2: "Yes, what is the price?",
                      HI_1: "Hello, can you talk?"}

    def fake(text, *, source_language_code, target_language_code, mode="modern-colloquial"):
        seen.append((text, source_language_code, target_language_code))
        return table[text]
    return fake


def test_english_turns_are_copied_through_and_never_sent(monkeypatch):
    seen = []
    monkeypatch.setattr(sarvam, "sarvam_translate_text", _fake_translate(seen))
    turns = [{"role": "AGENT", "content": TE_1, "timestamp": "00:00"},
             {"role": "USER", "content": EN_1, "timestamp": "00:04"},
             {"role": "USER", "content": TE_2, "timestamp": "00:09"},
             {"role": "AGENT", "content": "", "timestamp": "00:12"}]

    out = translate_turns(turns, "te", "en")

    assert [t["content_translated"] for t in out] == [
        "Hello sir, calling from Personiks", EN_1, "Yes, what is the price?", ""]
    assert [t["lang"] for t in out] == ["te", "en", "te", "en"]
    assert sorted(seen) == sorted([(TE_1, "te-IN", "en-IN"), (TE_2, "te-IN", "en-IN")])
    # the live turn fields survive untouched
    assert [(t["role"], t["timestamp"], t["content"]) for t in out] == [
        (t["role"], t["timestamp"], t["content"]) for t in turns]


def test_each_turn_is_translated_from_its_own_language(monkeypatch):
    seen = []
    monkeypatch.setattr(sarvam, "sarvam_translate_text", _fake_translate(seen))
    out = translate_turns([{"role": "AGENT", "content": HI_1}, {"role": "USER", "content": TE_2}], "te", "en")
    assert [t["content_translated"] for t in out] == ["Hello, can you talk?", "Yes, what is the price?"]
    assert sorted(seen) == sorted([(HI_1, "hi-IN", "en-IN"), (TE_2, "te-IN", "en-IN")])


def test_turns_are_translated_concurrently_in_order(monkeypatch):
    """Two Telugu turns must be in flight at the same time (a barrier that
    only opens when both have arrived); the output stays in transcript order."""
    barrier = threading.Barrier(2, timeout=5)
    seen = []

    def fake(text, *, source_language_code, target_language_code, mode="modern-colloquial"):
        barrier.wait()
        seen.append(text)
        return {TE_1: "one", TE_2: "two"}[text]
    monkeypatch.setattr(sarvam, "sarvam_translate_text", fake)

    out = translate_turns([{"content": TE_1}, {"content": EN_1}, {"content": TE_2}], "te", "en")

    assert [t["content_translated"] for t in out] == ["one", EN_1, "two"]
    assert set(seen) == {TE_1, TE_2}
    assert translation.TRANSLATE_WORKERS == 4


def test_a_failing_turn_fails_open_to_its_original(monkeypatch):
    def fake(text, **_):
        if text == TE_2:
            raise RuntimeError("mayura down")
        return "one"
    monkeypatch.setattr(sarvam, "sarvam_translate_text", fake)
    out = translate_turns([{"content": TE_1}, {"content": TE_2}], "te", "en")
    assert [t["content_translated"] for t in out] == ["one", TE_2]


def test_translate_strings_only_sends_non_target_strings_concurrently(monkeypatch):
    seen = []
    monkeypatch.setattr(sarvam, "sarvam_translate_text", _fake_translate(seen))
    assert translate_strings([TE_1, EN_1, "", HI_1]) == [
        "Hello sir, calling from Personiks", EN_1, "", "Hello, can you talk?"]
    assert len(seen) == 2


# ---------------------------------------------------------------------------
# The persisted document + endpoint cache
# ---------------------------------------------------------------------------

def test_transcript_en_is_returned_from_cache_without_a_provider_call(monkeypatch):
    seen = []
    monkeypatch.setattr(sarvam, "sarvam_translate_text", _fake_translate(seen))
    turns = [{"role": "AGENT", "content": TE_1}, {"role": "USER", "content": EN_1}]
    doc = build_transcript_en(turns, "te", "en")
    assert len(seen) == 1
    assert doc["source_sha256"] == transcript_fingerprint(turns) and doc["turn_count"] == 2
    assert doc["turns"] == [{"turn": 1, "lang": "te", "content_translated": "Hello sir, calling from Personiks"},
                            {"turn": 2, "lang": "en", "content_translated": EN_1}]

    # A later speaker-role fix rewrites `role`, not `content`: still a hit.
    fixed_roles = [{"role": "USER", "content": TE_1}, {"role": "AGENT", "content": EN_1}]
    out = translate_turns(fixed_roles, "te", "en", cached=doc)
    assert len(seen) == 1, "cache hit must not call the translator"
    assert [(t["role"], t["content_translated"]) for t in out] == [
        ("USER", "Hello sir, calling from Personiks"), ("AGENT", EN_1)]

    # Different text (re-transcribed) or a different target: miss.
    assert not cache_matches(doc, [{"content": TE_2}, {"content": EN_1}], "en")
    assert not cache_matches(doc, turns, "hi")
    assert not cache_matches({**doc, "version": 0}, turns, "en")
    translate_turns([{"content": TE_2}, {"content": EN_1}], "te", "en", cached=doc)
    assert len(seen) == 2


def test_translate_turns_keeps_the_signature_the_endpoint_calls_it_with():
    """`GET /calls/{id}/transcript/translate` calls
    `asyncio.to_thread(translate_turns, turns, source_lang, target)` — three
    positional arguments, in app/api/calls.py, which this wave does not own.
    `cached` must therefore stay keyword-only WITH a default, or the endpoint
    breaks on a call it cannot see."""
    import inspect

    params = inspect.signature(translate_turns).parameters
    positional = [name for name, p in params.items()
                  if p.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD]
    assert positional == ["turns", "source_lang", "target_lang"]
    assert params["target_lang"].default == "en"
    assert params["cached"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["cached"].default is None


def _org(db):
    org = Organization(id=str(uuid.uuid4()), name="Clinic", slug=f"clinic-{uuid.uuid4().hex[:8]}")
    db.add(org)
    db.flush()
    return org


def _call(db, org_id, call_id, *, language="te-IN", lead_id=None):
    call = AudioCall(call_id=call_id, org_id=org_id, lead_id=lead_id,
                     transcript={"language": language, "turns": [
                         {"role": "AGENT", "content": TE_1, "timestamp": "00:00"},
                         {"role": "USER", "content": EN_1, "timestamp": "00:04"},
                         {"role": "USER", "content": TE_2, "timestamp": "00:09"}]},
                     audio_file_url="local://x")
    db.add(call)
    db.commit()
    return call


def test_ensure_transcript_en_persists_once(db_session, monkeypatch):
    seen = []
    monkeypatch.setattr(sarvam, "sarvam_translate_text", _fake_translate(seen))
    org = _org(db_session)
    call = _call(db_session, org.id, "call_t1")

    first = ensure_transcript_en(db_session, call)
    again = ensure_transcript_en(db_session, call)

    assert first == again and first is not None
    assert len(seen) == 2, "two Telugu turns translated exactly once"
    db_session.expire_all()
    stored = db_session.query(AudioCall).filter(AudioCall.call_id == "call_t1").one().transcript_en
    assert stored["source_lang"] == "te" and stored["turn_count"] == 3
    assert [t["content_translated"] for t in stored["turns"]] == [
        "Hello sir, calling from Personiks", EN_1, "Yes, what is the price?"]

    # A re-transcribed call (different content) is translated afresh.
    call.transcript = {"language": "te-IN", "turns": [{"role": "USER", "content": TE_2}]}
    db_session.commit()
    ensure_transcript_en(db_session, call)
    assert len(seen) == 3 and call.transcript_en["turn_count"] == 1


def test_force_retranslates_the_same_transcript(db_session, monkeypatch):
    """The escape hatch for a provider fix: same turns, translated again."""
    seen = []
    monkeypatch.setattr(sarvam, "sarvam_translate_text", _fake_translate(seen))
    org = _org(db_session)
    call = _call(db_session, org.id, "call_force")

    ensure_transcript_en(db_session, call)
    first_stamp = call.transcript_en["translated_at"]
    ensure_transcript_en(db_session, call, force=True)

    assert len(seen) == 4, "two Telugu turns, translated twice"
    assert call.transcript_en["translated_at"] >= first_stamp


def test_ensure_transcript_en_with_no_turns_is_a_noop(db_session):
    org = _org(db_session)
    call = AudioCall(call_id="call_empty", org_id=org.id, transcript={"turns": []}, audio_file_url="local://x")
    db_session.add(call)
    db_session.commit()
    assert ensure_transcript_en(db_session, call) is None and call.transcript_en is None


# ---------------------------------------------------------------------------
# The Celery task (eager mode)
# ---------------------------------------------------------------------------

def test_persist_translation_task_is_idempotent_in_eager_mode(db_session, monkeypatch):
    seen = []
    monkeypatch.setattr(sarvam, "sarvam_translate_text", _fake_translate(seen))
    org = _org(db_session)
    _call(db_session, org.id, "call_task_1")

    first = persist_translation.apply(args=["call_task_1", org.id])
    second = persist_translation.apply(args=["call_task_1"])          # org resolved from the row

    assert first.successful() and first.result is True
    assert second.successful() and second.result is True
    assert len(seen) == 2, "a redelivery is a read, not a second translation"
    db_session.expire_all()
    stored = db_session.query(AudioCall).filter(AudioCall.call_id == "call_task_1").one().transcript_en
    assert stored is not None and stored["turn_count"] == 3


def test_persist_translation_task_runs_under_the_calls_tenant(db_session, monkeypatch):
    monkeypatch.setattr(sarvam, "sarvam_translate_text", _fake_translate([]))
    org_a, org_b = _org(db_session), _org(db_session)
    _call(db_session, org_a.id, "call_tenant_1")

    # The wrong tenant cannot see (or translate) another org's call.
    assert persist_translation_for(db_session, "call_tenant_1", org_b.id) is False
    assert persist_translation_for(db_session, "call_tenant_1", org_a.id) is True
    assert persist_translation_for(db_session, "call_missing") is False

    with tenant(org_a.id):
        assert db_session.query(AudioCall).filter(AudioCall.call_id == "call_tenant_1").one().transcript_en


def test_persist_translation_task_is_registered_on_the_translate_queue():
    from app.workers.celery_app import TASK_QUEUES, celery_app

    assert persist_translation.name == "leadpilot.persist_translation"
    assert persist_translation.queue == TRANSLATE_QUEUE == "translate"
    assert TRANSLATE_QUEUE in TASK_QUEUES
    assert persist_translation.name in celery_app.tasks

