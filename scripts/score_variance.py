"""
Repeatability harness — how much does the SAME call's score move when you
re-score it?

Why this exists: a coaching number that swings 50 points on identical input is
not usable, and nothing in this repo measured that. The 2026-09-07 audit found
the structured-output path sent no `temperature` at all, so scoring ran at the
provider's default; the same 30-turn transcript scored 16 times in the stored
data returned BANT 52-90 and agent total 22-74. `sarvam_extract` now pins
temperature; this script is how you check that it actually helped, and how you
re-check after any prompt change.

This is DIFFERENT from scripts/gold_set_eval.py: that one measures ACCURACY
against human labels (is the score right?). This one measures PRECISION
(is the score stable?). A dimension needs both before anyone is coached on it.

Usage:
  python scripts/score_variance.py                     # 5 auto-picked calls x 3 runs
  python scripts/score_variance.py --runs 5            # more runs per call
  python scripts/score_variance.py --calls call_a,call_b
  python scripts/score_variance.py --out report.json   # also dump raw results

Costs real API credits: one full analysis (scoring + sentiment) per run.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
try:
    sys.stdout.reconfigure(encoding="utf-8")  # Telugu/Hindi quotes on Windows
except Exception:
    pass

import argparse
import json
import logging
import statistics
import time

import app.database  # noqa: F401 — import first so the engine exists...
try:
    app.database.engine.echo = False  # ...then silence SQL echo
except Exception:
    pass
logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)

from app.config import settings
from app.utils.lead_analyzer import analyze_call

_DIMS = ["opening", "discovery", "pitch", "objection_handling", "closing"]


def _pick_calls(db, limit):
    """Calls where a score can actually move, spread across languages.

    Two filters matter here, both learned the hard way. Sorting purely by length
    picked the three LONGEST calls in the stored data — which turned out to be
    the three with BROKEN speaker separation, all scoring ~0 on every dimension.
    Measuring the stability of a number that is always zero says nothing. So:

      - skip transcripts whose AGENT/USER labels are untrustworthy (same test the
        analyzer uses to caveat them), and
      - prefer calls that previously scored above zero, which is where the model
        has real judgement to be inconsistent about.
    """
    from app.models import AudioCall, LeadAnalysis
    from app.utils.lead_analyzer import LeadAnalyzer

    analysed = {la.call_id: la for la in db.query(LeadAnalysis).filter(
        LeadAnalysis.status.in_(("completed", "not_relevant"))).all()}
    rows = []
    for c in db.query(AudioCall).all():
        la = analysed.get(c.call_id)
        if not la:
            continue
        t = c.transcript or {}
        turns = [x for x in (t.get("turns") or []) if (x.get("content") or "").strip()]
        if len(turns) < 8:
            continue
        if LeadAnalyzer._roles_are_unreliable(t.get("role_mapping"), turns):
            continue
        prior = (la.agent_debrief or {}).get("total_score") or 0
        rows.append((prior > 0, len(turns), c.call_id, t.get("language")))
    # scoreable first, then longest
    rows.sort(key=lambda r: (r[0], r[1]), reverse=True)

    picked, seen_langs = [], set()
    for scoreable, n, cid, lang in rows:  # one per language first, so it isn't all Telugu
        if lang not in seen_langs:
            seen_langs.add(lang)
            picked.append((cid, n, lang))
    for scoreable, n, cid, lang in rows:
        if len(picked) >= limit:
            break
        if cid not in {p[0] for p in picked}:
            picked.append((cid, n, lang))
    return picked[:limit]


def _one_run(transcript, org_context):
    t0 = time.time()
    r = analyze_call(transcript, org_context)
    elapsed = time.time() - t0
    if not r:
        return {"ok": False, "elapsed": elapsed}
    d = r["agent_debrief"]
    arc = r.get("sentiment_arc") or []
    return {
        "ok": True,
        "elapsed": elapsed,
        "verdict": r["lead_verdict"],
        "bant": r["bant_score"],
        "total": d["total_score"],
        "dims": {k: d[f"{k}_score"] for k in _DIMS},
        "punctuality": d.get("punctuality_score"),
        "evidence": {k: len(d.get(f"{k}_evidence") or []) for k in _DIMS},
        "arc_n": len(arc),
        "arc_mean": round(statistics.mean([a["score"] for a in arc]), 3) if arc else None,
        "relevant": r.get("is_relevant"),
    }


def _spread(values):
    vals = [v for v in values if isinstance(v, (int, float))]
    if not vals:
        return None
    return {"min": min(vals), "max": max(vals), "range": max(vals) - min(vals),
            "mean": round(statistics.mean(vals), 1),
            "stdev": round(statistics.pstdev(vals), 1) if len(vals) > 1 else 0.0}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3, help="re-scores per call (default 3)")
    ap.add_argument("--limit", type=int, default=5, help="how many calls to sample")
    ap.add_argument("--calls", help="comma-separated call_ids instead of auto-picking")
    ap.add_argument("--out", help="write raw results as JSON here")
    ap.add_argument("--usage", action="store_true",
                    help="show per-stage token usage (prompt/completion vs the budget). "
                         "The running server logs these anyway at INFO; this just turns "
                         "them on for a one-off measurement.")
    args = ap.parse_args()

    if args.usage:
        # app/main.py calls basicConfig(INFO) for the server, but a bare script
        # inherits the root default (WARNING), so sarvam._log_usage's INFO lines
        # were being discarded exactly when someone was trying to measure.
        logging.basicConfig(level=logging.INFO, format="%(message)s")
        logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
        logging.getLogger("httpx").setLevel(logging.WARNING)

    from app.database import SessionLocal
    from app.models import AudioCall, Organization

    db = SessionLocal()
    try:
        if args.calls:
            ids = [c.strip() for c in args.calls.split(",") if c.strip()]
            targets = []
            for cid in ids:
                c = db.query(AudioCall).filter(AudioCall.call_id == cid).first()
                if not c:
                    print(f"  skip {cid}: not found")
                    continue
                turns = (c.transcript or {}).get("turns") or []
                targets.append((cid, len(turns), (c.transcript or {}).get("language")))
        else:
            targets = _pick_calls(db, args.limit)

        if not targets:
            sys.exit("No suitable calls found.")

        provider = (settings.reasoning_provider or "sarvam").lower()
        model = settings.gemini_model if provider == "gemini" else settings.sarvam_chat_model
        print("=" * 74)
        print(f"REPEATABILITY  provider={provider}  model={model}  runs/call={args.runs}")
        print("=" * 74)

        results = {}
        for cid, n_turns, lang in targets:
            call = db.query(AudioCall).filter(AudioCall.call_id == cid).first()
            org_context = None
            if call.org_id:
                org = db.query(Organization).filter(Organization.id == call.org_id).first()
                if org:
                    org_context = {
                        "name": org.name, "industry": org.industry, "services": org.services,
                        "target_audience": org.target_audience, "brand_voice": org.brand_voice,
                        "usps": org.usps, "website_url": org.website_url,
                        "pricing_min": org.pricing_min, "pricing_max": org.pricing_max,
                        "competitors": org.competitors, "languages": org.languages,
                    }
            print(f"\n{cid}  ({n_turns} turns, {lang}, org_kb={'yes' if org_context else 'no'})")
            runs = []
            for i in range(args.runs):
                r = _one_run(call.transcript, org_context)
                runs.append(r)
                if not r["ok"]:
                    print(f"   run {i + 1}: FAILED after {r['elapsed']:.0f}s")
                    continue
                print(f"   run {i + 1}: {r['elapsed']:5.0f}s  verdict={r['verdict']:<5} "
                      f"bant={r['bant']:<3} total={r['total']:<3} punct={r['punctuality']} "
                      f"dims={list(r['dims'].values())} ev={sum(r['evidence'].values())} "
                      f"arc={r['arc_n']}/{n_turns}")
            results[cid] = {"turns": n_turns, "language": lang, "runs": runs}

            ok = [r for r in runs if r["ok"]]
            if len(ok) > 1:
                verdicts = {r["verdict"] for r in ok}
                print(f"   -> verdict {'STABLE' if len(verdicts) == 1 else 'UNSTABLE ' + str(sorted(verdicts))}"
                      f" | bant {_spread([r['bant'] for r in ok])}"
                      f" | total {_spread([r['total'] for r in ok])}")

        # ---- summary across every call ----
        print("\n" + "=" * 74)
        print("SUMMARY")
        print("-" * 74)
        all_ok = [r for v in results.values() for r in v["runs"] if r["ok"]]
        n_runs = sum(len(v["runs"]) for v in results.values())
        print(f"runs: {len(all_ok)}/{n_runs} succeeded"
              f" | median latency {statistics.median([r['elapsed'] for r in all_ok]):.0f}s" if all_ok else "no successful runs")
        stable = 0
        for cid, v in results.items():
            ok = [r for r in v["runs"] if r["ok"]]
            if len(ok) > 1 and len({r["verdict"] for r in ok}) == 1:
                stable += 1
        multi = [v for v in results.values() if len([r for r in v["runs"] if r["ok"]]) > 1]
        if multi:
            print(f"verdict stable on {stable}/{len(multi)} calls")
            tot_ranges = [max(t) - min(t) for t in
                          ([r["total"] for r in v["runs"] if r["ok"]] for v in multi) if t]
            bant_ranges = [max(b) - min(b) for b in
                           ([r["bant"] for r in v["runs"] if r["ok"]] for v in multi) if b]
            print(f"agent total  spread per call: max {max(tot_ranges)}, median {statistics.median(tot_ranges):.0f}")
            print(f"BANT         spread per call: max {max(bant_ranges)}, median {statistics.median(bant_ranges):.0f}")
            print("\nTarget (audit 2026-09-07): verdict stable on every call, totals within +/-8.")
        # evidence coverage — the audit found 34% of scored dims shipped no quote
        scored = missing = 0
        for r in all_ok:
            for k in _DIMS:
                if r["dims"].get(k):
                    scored += 1
                    if not r["evidence"].get(k):
                        missing += 1
        if scored:
            print(f"evidence: {scored - missing}/{scored} scored dimensions carry a quote "
                  f"({100 * (scored - missing) // scored}%)")
        print("=" * 74)

        if args.out:
            json.dump(results, open(args.out, "w", encoding="utf-8"), indent=2, ensure_ascii=False)
            print(f"raw results -> {args.out}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
