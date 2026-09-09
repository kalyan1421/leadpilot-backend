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
  python scripts/score_variance.py --mode both         # facts vs llm on the SAME calls
  python scripts/score_variance.py --out report.json   # also dump raw results

`--mode` picks the scoring path: `facts` (Phase 5 — one extraction call at
temperature 0, then the deterministic rubric), `llm` (the model emits the
scores), or `both`, which is the cutover check the architecture plan asks for
("run old and new side by side on the 3 variance calls; cut over when spread
<= 8"). It defaults to the configured SCORING_MODE. In `facts` mode the only
sampled step is the extraction, so any residual spread is a fact the model
saw differently, never rubric arithmetic.

Costs real API credits: one full analysis (scoring/extraction + sentiment) per
run, so `--mode both` costs twice a single-mode run.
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
from contextlib import contextmanager

import app.database  # noqa: F401 — import first so the engine exists...
try:
    app.database.engine.echo = False  # ...then silence SQL echo
except Exception:
    pass
logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)

from app.ai.rubric import RUBRIC_VERSION
from app.ai.scoring_mode import SCORING_MODE_ENV, scoring_mode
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




@contextmanager
def _scoring_mode(mode):
    """Run the block with SCORING_MODE pinned. `app.ai.scoring_mode` reads the
    environment on every call, so this is all it takes to score the same
    transcript both ways in one process — which is the whole point of
    `--mode both` during the Phase 5 cutover."""
    previous = os.environ.get(SCORING_MODE_ENV)
    os.environ[SCORING_MODE_ENV] = mode
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(SCORING_MODE_ENV, None)
        else:
            os.environ[SCORING_MODE_ENV] = previous


def _one_run(transcript, org_context, mode):
    t0 = time.time()
    with _scoring_mode(mode):
        r = analyze_call(transcript, org_context)
    elapsed = time.time() - t0
    if not r:
        return {"ok": False, "mode": mode, "elapsed": elapsed}
    d = r["agent_debrief"]
    arc = r.get("sentiment_arc") or []
    return {
        "ok": True,
        "mode": r.get("scoring_mode", mode),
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
        "rubric_version": r.get("rubric_version"),
    }


def _spread(values):
    vals = [v for v in values if isinstance(v, (int, float))]
    if not vals:
        return None
    return {"min": min(vals), "max": max(vals), "range": max(vals) - min(vals),
            "mean": round(statistics.mean(vals), 1),
            "stdev": round(statistics.pstdev(vals), 1) if len(vals) > 1 else 0.0}


def _summarise(results, label):
    """Print the stability summary for one mode. Returns (verdict_stable,
    calls_with_more_than_one_run, max_total_spread, max_bant_spread) so
    `--mode both` can put the two side by side."""
    print("\n" + "-" * 74)
    print(f"SUMMARY — {label}")
    print("-" * 74)
    all_ok = [r for v in results.values() for r in v["runs"] if r["ok"]]
    n_runs = sum(len(v["runs"]) for v in results.values())
    if not all_ok:
        print("no successful runs")
        return (0, 0, None, None)
    print(f"runs: {len(all_ok)}/{n_runs} succeeded"
          f" | median latency {statistics.median([r['elapsed'] for r in all_ok]):.0f}s")

    stable = 0
    for v in results.values():
        ok = [r for r in v["runs"] if r["ok"]]
        if len(ok) > 1 and len({r["verdict"] for r in ok}) == 1:
            stable += 1
    multi = [v for v in results.values() if len([r for r in v["runs"] if r["ok"]]) > 1]
    max_total = max_bant = None
    if multi:
        print(f"verdict stable on {stable}/{len(multi)} calls")
        tot_ranges = [max(t) - min(t) for t in
                      ([r["total"] for r in v["runs"] if r["ok"]] for v in multi) if t]
        bant_ranges = [max(b) - min(b) for b in
                       ([r["bant"] for r in v["runs"] if r["ok"]] for v in multi) if b]
        max_total, max_bant = max(tot_ranges), max(bant_ranges)
        print(f"agent total  spread per call: max {max_total}, median {statistics.median(tot_ranges):.0f}")
        print(f"BANT         spread per call: max {max_bant}, median {statistics.median(bant_ranges):.0f}")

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
    return (stable, len(multi), max_total, max_bant)


def _org_context(db, call):
    from app.models import Organization
    if not call.org_id:
        return None
    org = db.query(Organization).filter(Organization.id == call.org_id).first()
    if not org:
        return None
    return {
        "name": org.name, "industry": org.industry, "services": org.services,
        "target_audience": org.target_audience, "brand_voice": org.brand_voice,
        "usps": org.usps, "website_url": org.website_url,
        "pricing_min": org.pricing_min, "pricing_max": org.pricing_max,
        "competitors": org.competitors, "languages": org.languages,
    }


def _run_mode(db, targets, mode, runs_per_call):
    """Score every target `runs_per_call` times in one scoring mode."""
    from app.models import AudioCall

    results = {}
    for cid, n_turns, lang in targets:
        call = db.query(AudioCall).filter(AudioCall.call_id == cid).first()
        org_context = _org_context(db, call)
        print(f"\n[{mode}] {cid}  ({n_turns} turns, {lang}, org_kb={'yes' if org_context else 'no'})")
        runs = []
        for i in range(runs_per_call):
            r = _one_run(call.transcript, org_context, mode)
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
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3, help="re-scores per call (default 3)")
    ap.add_argument("--limit", type=int, default=5, help="how many calls to sample")
    ap.add_argument("--calls", help="comma-separated call_ids instead of auto-picking")
    ap.add_argument("--mode", choices=("facts", "llm", "both"), default=scoring_mode(),
                    help="scoring path to measure: `facts` (Stage A extraction + the Python "
                         "rubric), `llm` (the model emits the scores), or `both` — the same "
                         "calls scored both ways, which is the Phase 5 cutover check. "
                         "Defaults to the configured SCORING_MODE.")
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
    from app.models import AudioCall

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

        modes = ["facts", "llm"] if args.mode == "both" else [args.mode]
        provider = (settings.reasoning_provider or "sarvam").lower()
        model = settings.gemini_model if provider == "gemini" else settings.sarvam_chat_model
        print("=" * 74)
        rubric_note = f"  rubric=v{RUBRIC_VERSION}" if "facts" in modes else ""
        print(f"REPEATABILITY  provider={provider}  model={model}  "
              f"runs/call={args.runs}  mode={'+'.join(modes)}{rubric_note}")
        print("=" * 74)

        by_mode = {mode: _run_mode(db, targets, mode, args.runs) for mode in modes}

        print("\n" + "=" * 74)
        summaries = {mode: _summarise(results, mode) for mode, results in by_mode.items()}
        if len(modes) > 1:
            print("\n" + "-" * 74)
            print("FACTS vs LLM")
            print("-" * 74)
            for mode, (stable, n_calls, max_total, max_bant) in summaries.items():
                print(f"{mode:6} verdict stable {stable}/{n_calls} calls | "
                      f"max agent-total spread {max_total} | max BANT spread {max_bant}")
        print("\nTarget (audit 2026-09-07): verdict stable on every call, totals within +/-8.")
        print("=" * 74)

        if args.out:
            payload = by_mode[modes[0]] if len(modes) == 1 else by_mode
            with open(args.out, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, ensure_ascii=False)
            print(f"raw results -> {args.out}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
