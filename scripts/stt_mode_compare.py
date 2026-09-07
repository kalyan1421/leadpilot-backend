"""
Compare Sarvam STT modes on the SAME recording, turn by turn.

Why: Indian telecalling is code-mixed — a rep says "Hello sir, mee budget enta?"
in one breath. In the default `transcribe` mode Saaras writes the whole utterance
in the detected script, so English words come back TRANSLITERATED into Telugu
("హలో ఈజ్ ది సపన్?" for "Hello, is this Sapan?"). That is bad twice over: a
founder reading the transcript sees gibberish, and the analysis LLM has to
recover English through a phonetic Telugu spelling before it can score anything.

`codemix` mode is Sarvam's answer to exactly this — each language written in its
own script. This script measures whether it actually helps on OUR recordings
rather than assuming it does.

Usage:
  python scripts/stt_mode_compare.py --call call_9676364171_85acffc7
  python scripts/stt_mode_compare.py --file Audio/Nitish.mp3.mpeg
  python scripts/stt_mode_compare.py --call <id> --modes transcribe,codemix,verbatim

Costs real credits: one STT job per mode (~Rs 45/hr of audio, so pennies).
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import argparse
import logging
import time

import app.database  # noqa: F401
try:
    app.database.engine.echo = False
except Exception:
    pass
logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)

from app.utils.sarvam import transcribe_file

# Devanagari / Telugu / Tamil / Kannada / Malayalam blocks.
_INDIC = re.compile(r"[ऀ-ॿఀ-౿஀-௿ಀ-೿ഀ-ൿ]")
_LATIN = re.compile(r"[A-Za-z]")


def _script_mix(turns):
    """How the transcript is distributed across scripts.

    A code-mixed call transcribed well shows BOTH scripts. A call where English
    has been transliterated into an Indic script shows almost no Latin at all —
    which is the failure this script exists to detect.
    """
    indic = latin = both = 0
    for t in turns:
        text = t.get("content") or ""
        has_i, has_l = bool(_INDIC.search(text)), bool(_LATIN.search(text))
        if has_i and has_l:
            both += 1
        elif has_i:
            indic += 1
        elif has_l:
            latin += 1
    return {"indic_only": indic, "latin_only": latin, "mixed": both}


def _resolve(args):
    if args.file:
        return args.file, os.path.basename(args.file)
    from app.database import SessionLocal
    from app.models import AudioCall

    db = SessionLocal()
    try:
        call = db.query(AudioCall).filter(AudioCall.call_id == args.call).first()
        if not call:
            sys.exit(f"Call {args.call} not found")
        path = os.path.join(getattr(__import__("app.config", fromlist=["settings"]).settings,
                                    "local_storage_path", "./local_storage"),
                            "calls", args.call, "audio.mp3")
        if not os.path.exists(path):
            sys.exit(f"No local audio for {args.call} (looked in {path})")
        return path, args.call
    finally:
        db.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--call", help="call_id whose stored audio to use")
    ap.add_argument("--file", help="audio file path instead of a call_id")
    ap.add_argument("--modes", default="transcribe,codemix",
                    help="comma-separated Sarvam STT modes to compare")
    ap.add_argument("--turns", type=int, default=10, help="turns to print per mode")
    args = ap.parse_args()
    if not args.call and not args.file:
        sys.exit("Pass --call or --file")

    path, label = _resolve(args)
    modes = [m.strip() for m in args.modes.split(",") if m.strip()]

    print("=" * 90)
    print(f"STT MODE COMPARISON  {label}")
    print("=" * 90)

    results = {}
    for mode in modes:
        t0 = time.time()
        try:
            out = transcribe_file(path, mode=mode, with_diarization=True, num_speakers=2)
        except Exception as e:
            print(f"\n[{mode}] FAILED: {str(e)[:160]}")
            continue
        elapsed = time.time() - t0
        turns = out.get("turns") or []
        results[mode] = out
        mix = _script_mix(turns)
        words = sum(len((t.get("content") or "").split()) for t in turns)
        print(f"\n--- mode={mode}  ({elapsed:.1f}s, lang={out.get('language')}, "
              f"quality={out.get('quality')}, {len(turns)} turns, {words} words) ---")
        print(f"    script mix: {mix['indic_only']} Indic-only turns, "
              f"{mix['latin_only']} Latin-only, {mix['mixed']} genuinely mixed")
        for i, t in enumerate(turns[:args.turns], 1):
            print(f"    {i:>2} [{t.get('role','?'):<5}] {t.get('timestamp','')}  "
                  f"{(t.get('content') or '')[:78]}")

    if len(results) >= 2:
        print("\n" + "=" * 90)
        print("VERDICT")
        print("-" * 90)
        base = modes[0]
        for mode in modes[1:]:
            if base not in results or mode not in results:
                continue
            a, b = _script_mix(results[base]["turns"]), _script_mix(results[mode]["turns"])
            gain = (b["latin_only"] + b["mixed"]) - (a["latin_only"] + a["mixed"])
            print(f"{mode} vs {base}: turns containing real Latin text "
                  f"{a['latin_only'] + a['mixed']} -> {b['latin_only'] + b['mixed']} ({gain:+d})")
            if gain > 0:
                print(f"  -> {mode} recovers English that {base} was transliterating. "
                      f"Worth switching SARVAM_STT_MODE.")
            elif gain < 0:
                print(f"  -> {mode} transliterates MORE than {base}. Keep {base}.")
            else:
                print(f"  -> no difference in script handling on this call. "
                      f"Read the turns above before deciding.")
        print("=" * 90)
        print("NOTE: script mix is a proxy, not a judgement of accuracy. Read the actual")
        print("turns — the question is whether the English words are RIGHT, not just Latin.")


if __name__ == "__main__":
    main()
