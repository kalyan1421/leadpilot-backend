"""
Build a human-labelling worksheet for the gold set.

The gold set is the ONLY thing that can move a score dimension from `beta` to
`validated` (see scripts/gold_set_eval.py and config/score_dimensions.json), and
as of 2026-09-07 it had never been created — every dimension the app shows is
still labelled "still being verified". The blocker was never the harness, it was
the cost of labelling: a rater had to dig each call out of the database, read the
transcript, and hand-write JSON.

This does that prep. It picks real calls, writes a ready-to-fill gold_set.json
skeleton, and a Markdown worksheet with each call's full numbered transcript so a
rater can score it end to end without touching the database.

METHOD NOTE — the AI's own scores are NOT shown by default, on purpose. If the
rater sees "Discovery 14/20" before writing their own number, they anchor to it
and the resulting MAE flatters the model. Score first, then compare. `--show-ai`
exists only for reviewing a finished label set.

Usage:
  python scripts/gold_set_prepare.py                  # 30 calls -> worksheet + skeleton
  python scripts/gold_set_prepare.py --limit 10
  python scripts/gold_set_prepare.py --show-ai        # review mode (anchors — not for labelling)

Then: fill the scores in gold_set.json (ideally 2 raters, averaged) and run
  python scripts/gold_set_eval.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import argparse
import json
import logging

import app.database  # noqa: F401
try:
    app.database.engine.echo = False
except Exception:
    pass
logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)

from app.utils.lead_analyzer import LeadAnalyzer

GOLD = "gold_set.json"
WORKSHEET = "gold_set_worksheet.md"

# 0-20 dimensions plus punctuality on its own 0-10 scale (the /score endpoint
# renders punctuality with a trust status from the same config file, so it needs
# to be labellable too).
DIMS = [
    ("opening", 20, "Greets, names self + company, states purpose, checks they can talk."),
    ("discovery", 20, "Asks about need, situation, budget, timeline, who decides. Listens."),
    ("pitch", 20, "Explains the offering against the STATED need, with specifics."),
    ("objection_handling", 20, "Acknowledges the concern, answers with facts, confirms it's resolved. "
                               "If no objection was raised, score how well doubts were pre-empted (~10-14)."),
    ("closing", 20, "Asks for a concrete commitment, confirms details, clear next step. "
                    "Just saying goodbye = 5 or less."),
    ("punctuality", 10, "Pacing from the timestamps: no dead air, moves through the stages."),
]

_ANCHORS_20 = "0 = didn't happen | 5 = weak/incomplete | 10 = adequate | 15 = good | 20 = excellent"
_ANCHORS_10 = "0 = long gaps / no progress | 5 = some drift | 10 = brisk, no dead air"


def _pick(db, limit):
    """Prefer real conversations, spread across languages and lengths."""
    from app.models import AudioCall, LeadAnalysis

    analysed = {la.call_id: la for la in db.query(LeadAnalysis).filter(
        LeadAnalysis.status.in_(("completed", "not_relevant"))).all()}
    rows, skipped = [], []
    for c in db.query(AudioCall).all():
        la = analysed.get(c.call_id)
        if not la:
            continue
        t = c.transcript or {}
        turns = [x for x in (t.get("turns") or []) if (x.get("content") or "").strip()]
        # A 3-turn voicemail teaches a rater nothing about discovery or closing.
        if len(turns) < 8:
            continue
        # Skip calls whose AGENT/USER labels can't be trusted. A rater scoring
        # "did the telecaller open well?" against a transcript where speaker
        # separation failed is labelling noise, and that noise then becomes the
        # yardstick every dimension is validated against. Found in stored data:
        # a 99-turn call with 92 consecutive turns on one role, every
        # speaker_id null.
        if LeadAnalyzer._roles_are_unreliable(t.get("role_mapping"), turns):
            skipped.append((c.call_id, len(turns)))
            continue
        rows.append({"call": c, "la": la, "turns": turns, "lang": t.get("language"),
                     "quality": t.get("quality"), "role_mapping": t.get("role_mapping")})
    # Longest first within each language, interleaved, so the sample isn't all Telugu.
    by_lang = {}
    for r in sorted(rows, key=lambda r: -len(r["turns"])):
        by_lang.setdefault(r["lang"], []).append(r)
    out, i = [], 0
    while len(out) < limit and any(v[i:] for v in by_lang.values()):
        for lang in sorted(by_lang):
            if len(out) >= limit:
                break
            if i < len(by_lang[lang]):
                out.append(by_lang[lang][i])
        i += 1
    return out[:limit], skipped


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=30,
                    help="calls to include (the eval bar needs >=8; 30-50 is the target)")
    ap.add_argument("--show-ai", action="store_true",
                    help="include the AI's scores — ANCHORS the rater, use only to review")
    args = ap.parse_args()

    from app.database import SessionLocal

    db = SessionLocal()
    try:
        picked, skipped = _pick(db, args.limit)
        if skipped:
            print(f"Excluded {len(skipped)} call(s) with unreliable speaker separation "
                  "(labelling those would poison the gold set):")
            for cid, n in skipped[:5]:
                print(f"   - {cid} ({n} turns)")
            if len(skipped) > 5:
                print(f"   ... and {len(skipped) - 5} more")
        if not picked:
            sys.exit("No analysed calls with >=8 turns AND reliable speaker labels found.")

        if os.path.exists(GOLD):
            sys.exit(f"{GOLD} already exists — move or delete it first so labels aren't lost.")

        skeleton = [{"call_id": r["call"].call_id,
                     "labels": {d: None for d, _, _ in DIMS}} for r in picked]
        json.dump(skeleton, open(GOLD, "w", encoding="utf-8"), indent=2)

        L = []
        L.append("# Gold-set labelling worksheet\n")
        L.append(f"{len(picked)} calls. For each one, read the transcript and write a score for "
                 "every dimension into `gold_set.json` (same order as below).\n")
        L.append("**Score what the TELECALLER (AGENT) did**, not how good the lead was. "
                 "Two raters should label independently; average the two.\n")
        L.append("If a transcript's speaker labels still look swapped to you, leave that call's "
                 "scores null rather than guessing — a wrong label makes the score meaningless.\n")
        L.append(f"- 0-20 dimensions: `{_ANCHORS_20}`\n")
        L.append(f"- punctuality (0-10): `{_ANCHORS_10}`\n")
        if args.show_ai:
            L.append("\n> ⚠️ REVIEW MODE — the AI's own scores are shown below. Do not label from "
                     "this version; it anchors your judgement.\n")
        L.append("\n---\n")

        for n, r in enumerate(picked, 1):
            call, la, turns = r["call"], r["la"], r["turns"]
            L.append(f"\n## {n}. `{call.call_id}`\n")
            L.append(f"- language: **{r['lang']}** · turns: **{len(turns)}** · "
                     f"stt quality: **{r['quality'] or 'unknown'}** · "
                     f"speaker mapping: **{r['role_mapping'] or 'legacy/unrecorded'}** · "
                     f"analysis: **{la.status}**\n")
            audio = "yes" if call.audio_file_url else "no recording stored"
            L.append(f"- audio available: {audio}\n")
            L.append("\n### Transcript\n\n```\n")
            for i, t in enumerate(turns, 1):
                ts = (t.get("timestamp") or "").strip()
                stamp = f" @{ts}" if ts else ""
                L.append(f"Turn {i} [{(t.get('role') or '?').upper()}]{stamp}: "
                         f"{(t.get('content') or '').strip()}\n")
            L.append("```\n")
            L.append("\n### Your scores\n\n")
            L.append("| dimension | max | your score | what it means |\n|---|---:|---:|---|\n")
            for d, mx, meaning in DIMS:
                L.append(f"| {d} | {mx} | ____ | {meaning} |\n")
            if args.show_ai:
                deb = la.agent_debrief or {}
                L.append("\n<details><summary>AI scores (anchoring — review only)</summary>\n\n")
                for d, mx, _ in DIMS:
                    note = deb.get(f"{d}_note") or ""
                    ev = deb.get(f"{d}_evidence") or []
                    cited = ", ".join("T{}".format(e.get("turn")) for e in ev)
                    quote = f" — cites {cited}" if cited else " — no evidence"
                    L.append(f"- **{d}**: {deb.get(f'{d}_score')}/{mx} · {note}{quote}\n")
                L.append(f"\nverdict {la.lead_verdict} · BANT {la.bant_score}\n</details>\n")
            L.append("\n---\n")

        open(WORKSHEET, "w", encoding="utf-8").write("".join(L))
        print(f"Wrote {WORKSHEET} ({len(picked)} calls) and {GOLD} (skeleton).")
        print(f"Languages: {sorted({r['lang'] for r in picked})}")
        print("\nNext: label every call in gold_set.json, then run:")
        print("  python scripts/gold_set_eval.py")
    finally:
        db.close()


if __name__ == "__main__":
    main()
