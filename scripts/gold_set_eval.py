#!/usr/bin/env python
"""
Gold-set evaluation harness — turns "trust" into a MEASURABLE, per-dimension gate.

Council requirement #4: a score dimension is not trustworthy until it clears a bar vs
HUMAN raters. This compares the AI's per-dimension scores to a human-labeled gold set,
computes per-dimension MAE + correlation, and (with --write) promotes dimensions that
pass to "validated" in config/score_dimensions.json (what the /score endpoint gates on).

Usage:
  python scripts/gold_set_eval.py --template     # write a gold_set.json template to fill in
  python scripts/gold_set_eval.py                # evaluate vs gold_set.json, print report (dry run)
  python scripts/gold_set_eval.py --from-ledger  # ... scoring from STORED Stage A output (no model calls)
  python scripts/gold_set_eval.py --write        # also update config/score_dimensions.json

gold_set.json format (use 30-50 calls; ideally 2 human raters per call, averaged):
[ {"call_id": "call_xxx", "labels": {"opening":16,"discovery":14,"pitch":15,
                                      "objection_handling":12,"closing":10}}, ... ]

Acceptance bar (tune below): MAE <= 3.0 on the 0-20 scale AND >= 8 labeled calls.

**--from-ledger** (architecture plan §5.5: "runs against the stored Stage A outputs,
not by re-running the model"). It reads the newest successful `extract` row in
`llm_generations` for each gold call, re-parses it into `CallFacts`, and re-runs
Stage B (`app.ai.rubric`) over it. So a rubric change can be evaluated against the
whole gold set for free, in CI, deterministically — no API credits, no provider
variance between the run that produced the labels and the run being graded. Only a
PROMPT change needs the model again.

`evaluate(labels, predictions)` at the bottom of the imports section is pure — no DB,
no network — so any other script that has (human, ai) pairs can import it rather than
writing the MAE loop a second time.
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import argparse
import json
import math
import statistics
from typing import Any, Dict, List, Mapping, Optional, Sequence

# Each dimension with its scale. punctuality is 0-10, not 0-20 — it was missing
# here entirely, so it could never be promoted out of `beta` even though
# GET /api/calls/{id}/score renders it with a trust status from this same config.
DIMS_SCALED = [("opening", 20), ("discovery", 20), ("pitch", 20),
               ("objection_handling", 20), ("closing", 20), ("punctuality", 10)]
DIMS = [d for d, _ in DIMS_SCALED]
DIM_SCALES: Dict[str, int] = dict(DIMS_SCALED)
GOLD = "gold_set.json"
STATUS = os.path.join("config", "score_dimensions.json")
# Acceptance bar on the 0-20 scale. A dimension scored 0-10 gets a proportional
# bar (1.5) — the same relative tolerance, not a free pass for being on a
# smaller scale.
MAE_BAR = 3.0
MIN_N = 8


def bar_for(dim: str, *, scales: Mapping[str, int] = DIM_SCALES, mae_bar: float = MAE_BAR) -> float:
    """The MAE a dimension must beat, scaled to its own range."""
    return mae_bar * scales.get(dim, 20) / 20.0


# ---------------------------------------------------------------------------
# The measurement itself — pure: no DB, no network, no printing
# ---------------------------------------------------------------------------

def evaluate(labels: Sequence[Mapping[str, Any]], predictions: Sequence[Mapping[str, Any]], *,
             dims: Sequence[str] = tuple(DIMS), scales: Mapping[str, int] = DIM_SCALES,
             mae_bar: float = MAE_BAR, min_n: int = MIN_N) -> Dict[str, Any]:
    """Per-dimension MAE, correlation and trust status for index-aligned
    human labels and AI predictions.

    `labels[i]` and `predictions[i]` describe the SAME call: each is a mapping
    of dimension name to a number. A dimension missing (or non-numeric, or a
    bool, which `isinstance(True, int)` would otherwise wave through) on
    either side is skipped for that call, so a partially-labelled call still
    contributes the dimensions it does carry.

    Returns::

        {"calls": 12,
         "dimensions": {"opening": {"n": 12, "mae": 2.4, "corr": 0.71,
                                    "bar": 3.0, "scale": 20, "status": "validated"}, ...},
         "status": {"opening": "validated", ...}}

    A dimension with no usable pairs gets `n=0, mae=None, status="beta"`.
    """
    if len(labels) != len(predictions):
        raise ValueError(f"labels ({len(labels)}) and predictions ({len(predictions)}) must be index-aligned")

    def number(value: Any) -> Optional[float]:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value) if math.isfinite(float(value)) else None

    out: Dict[str, Any] = {"calls": len(labels), "dimensions": {}, "status": {}}
    for dim in dims:
        pairs = []
        for label_row, prediction_row in zip(labels, predictions):
            human, ai = number((label_row or {}).get(dim)), number((prediction_row or {}).get(dim))
            if human is not None and ai is not None:
                pairs.append((human, ai))
        n = len(pairs)
        bar = bar_for(dim, scales=scales, mae_bar=mae_bar)
        if n == 0:
            out["dimensions"][dim] = {"n": 0, "mae": None, "corr": None, "bar": bar,
                                      "scale": scales.get(dim, 20), "status": "beta"}
            out["status"][dim] = "beta"
            continue
        mae = sum(abs(h - a) for h, a in pairs) / n
        humans, ais = [h for h, _ in pairs], [a for _, a in pairs]
        # A correlation needs two points and variance on both sides; a gold set
        # where every call scored the same has none, and that is not an error.
        corr = (statistics.correlation(humans, ais)
                if n >= 2 and len(set(humans)) > 1 and len(set(ais)) > 1 else None)
        status = "validated" if (mae <= bar and n >= min_n) else "beta"
        out["dimensions"][dim] = {"n": n, "mae": round(mae, 3), "corr": None if corr is None else round(corr, 3),
                                  "bar": bar, "scale": scales.get(dim, 20), "status": status}
        out["status"][dim] = status
    return out


# ---------------------------------------------------------------------------
# Prediction sources
# ---------------------------------------------------------------------------

def _stored_or_live_scores(call_id: str) -> Optional[Dict[str, Any]]:
    """Per-dimension AI scores for a call — prefers stored analysis, else runs it
    (which costs credits and re-samples the model)."""
    from app.database import SessionLocal
    from app.models import AudioCall, LeadAnalysis
    from app.utils.lead_analyzer import analyze_call
    db = SessionLocal()
    try:
        la = db.query(LeadAnalysis).filter(
            LeadAnalysis.call_id == call_id, LeadAnalysis.status == "completed").first()
        deb = la.agent_debrief if la else None
        if not deb:
            call = db.query(AudioCall).filter(AudioCall.call_id == call_id).first()
            if not call:
                return None
            a = analyze_call(call.transcript or {"turns": []})
            deb = a.get("agent_debrief") if a else None
        return {d: (deb or {}).get(f"{d}_score") for d in DIMS} if deb else None
    finally:
        db.close()


def _ledger_scores(call_id: str) -> Optional[Dict[str, Any]]:
    """Re-run Stage B over the newest STORED Stage A extraction for this call.

    No model call: the ledger already holds the exact JSON the extractor
    returned (`llm_generations.raw_response` for stage `extract`), so the
    rubric can be re-scored over real traffic as often as it changes. The
    transcript supplies speaker roles and timestamps, and the stored
    sentiment arc supplies the one sentiment input the rubric takes.
    """
    from app.ai import rubric
    from app.ai.extract import EXTRACT_STAGE, parse_facts
    from app.database import SessionLocal
    from app.models import AudioCall, LeadAnalysis
    from app.models_llm import LlmGeneration
    from app.utils.lead_intelligence import _avg_sentiment

    db = SessionLocal()
    try:
        row = (db.query(LlmGeneration)
               .filter(LlmGeneration.call_id == call_id,
                       LlmGeneration.stage == EXTRACT_STAGE,
                       LlmGeneration.finish_reason == "stop",
                       LlmGeneration.raw_response != "")
               .order_by(LlmGeneration.created_at.desc())
               .first())
        if row is None:
            return None
        call = db.query(AudioCall).filter(AudioCall.call_id == call_id).first()
        turns = ((call.transcript or {}).get("turns") or []) if call else []
        if not turns:
            return None
        la = db.query(LeadAnalysis).filter(LeadAnalysis.call_id == call_id).first()
        arc = (la.sentiment_arc if la else None) or []

        facts = parse_facts(json.loads(row.raw_response), len(turns))
        shape = rubric.call_shape(turns, prospect_sentiment_mean=_avg_sentiment(arc))
        result = rubric.score_call(facts, shape)
    finally:
        db.close()

    scores = {dim: d.score for dim, d in result.agent.items()}
    scores["punctuality"] = result.punctuality.score
    return scores


def template() -> None:
    if os.path.exists(GOLD):
        print(f"{GOLD} already exists — refusing to overwrite existing labels.")
        return
    with open(GOLD, "w", encoding="utf-8") as fh:
        json.dump([{"call_id": "<paste a real call_id>", "labels": {d: 0 for d in DIMS}}], fh, indent=2)
    print(f"Wrote {GOLD} template — fill 30-50 calls with human scores per dimension, then re-run.")
    print("Easier: `python scripts/gold_set_prepare.py` picks real calls and writes a "
          "transcript worksheet to label from.")


def _collect(gold: Sequence[Mapping[str, Any]], from_ledger: bool):
    """(labels, predictions, used_call_ids) — index-aligned, skipping calls
    with no AI scores available."""
    source = _ledger_scores if from_ledger else _stored_or_live_scores
    labels: List[Dict[str, Any]] = []
    predictions: List[Dict[str, Any]] = []
    used: List[str] = []
    for row in gold:
        call_id = row.get("call_id")
        if not call_id or call_id.startswith("<"):
            continue
        ai = source(call_id)
        if not ai:
            print(f"  skip {call_id}: " + ("no stored `extract` generation" if from_ledger else "no AI scores"))
            continue
        labels.append(dict(row.get("labels") or {}))
        predictions.append(ai)
        used.append(call_id)
    return labels, predictions, used


def _print_report(report: Dict[str, Any], *, from_ledger: bool) -> None:
    source = "stored Stage A extractions, rubric re-run" if from_ledger else "stored/live analyses"
    print(f"\nGold-set eval — {report['calls']} call(s) — source: {source}\n" + "=" * 72)
    for dim, stats in report["dimensions"].items():
        if stats["n"] == 0:
            print(f"{dim:22} no data")
            continue
        corr = "  n/a " if stats["corr"] is None else f"{stats['corr']:+.2f}"
        tag = "VALIDATED ✓" if stats["status"] == "validated" else f"beta (need MAE<={stats['bar']:.1f}, n>={MIN_N})"
        print(f"{dim:22} n={stats['n']:3}  MAE={stats['mae']:4.1f}  corr={corr}  ->  {tag}")


def _write_status(result: Mapping[str, str]) -> None:
    # Merge, don't clobber: the file carries an explanatory _comment and may
    # carry a deliberate "hidden" set by a human to suppress a dimension in
    # the UI. A blind rewrite silently un-hid it and dropped the docs.
    try:
        with open(STATUS, encoding="utf-8") as fh:
            existing = json.load(fh)
    except (OSError, json.JSONDecodeError):
        existing = {}
    merged = dict(existing)
    for dim, status in result.items():
        if existing.get(dim) == "hidden":
            print(f"  keeping {dim} hidden (set manually)")
            continue
        merged[dim] = status
    with open(STATUS, "w", encoding="utf-8") as fh:
        json.dump(merged, fh, indent=2)
    print(f"\nWrote {STATUS}: {merged}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--template", action="store_true", help=f"write a {GOLD} template and exit")
    ap.add_argument("--from-ledger", action="store_true",
                    help="score from the newest stored `extract` generation per call (no model calls)")
    ap.add_argument("--write", action="store_true", help=f"update {STATUS} with the resulting statuses")
    ap.add_argument("--out", help="also write the full report as JSON here")
    args = ap.parse_args()

    if args.template:
        template()
        return 0
    if not os.path.exists(GOLD):
        print(f"No {GOLD}. Run:  python scripts/gold_set_eval.py --template")
        return 1

    with open(GOLD, encoding="utf-8") as fh:
        gold = json.load(fh)
    labels, predictions, used = _collect(gold, args.from_ledger)
    report = evaluate(labels, predictions)
    report["source"] = "ledger" if args.from_ledger else "analysis"
    report["call_ids"] = used
    _print_report(report, from_ledger=args.from_ledger)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, ensure_ascii=False)
        print(f"\nreport -> {args.out}")
    if args.write:
        _write_status(report["status"])
    else:
        print(f"\n(dry run — re-run with --write to update {STATUS})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
