"""
Eval smoke — the CI-safe half of the accuracy loop. NO provider calls, ever.

The audit (§3 finding 2) found the trust gate had never fired: 25 gold-set
calls, 150 label slots, 0 labels, every dimension `beta`. This script is what
runs nightly so that state is visible instead of silent:

  1. Loads gold_set.json and reports label coverage (labelled slots / total).
  2. When labels exist, compares them to the LATEST STORED analysis for each
     labelled call (lead_analysis.agent_debrief, status=completed) — never by
     re-running the model, which is what makes it reproducible and free.
  3. Exit 0 with a summary when there is nothing to check yet; exit 1 when a
     labelled dimension misses its MAE bar.

The bar and dimension list are imported read-only from scripts/gold_set_eval.py
(DIMS_SCALED, MAE_BAR, MIN_N, _bar_for). The MAE loop itself is re-implemented
here: gold_set_eval keeps that logic inline in main() and falls back to a LIVE
model call for any call without a stored analysis, which is exactly what this
script must not do. Factoring a pure `evaluate()` out of gold_set_eval and
importing it here is the right follow-up once that file's owner lands it.

Usage:
  python scripts/eval_smoke.py                       # gold_set.json in the repo root
  python scripts/eval_smoke.py --gold path.json      # another label file
  python scripts/eval_smoke.py --min-n 8             # only fail on n >= 8 (the promotion bar)
  python scripts/eval_smoke.py --json                # machine-readable report

DATABASE_URL must point at a database that holds the analyses for the labelled
calls; a fresh CI database has none, and the script says so rather than failing.
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))   # repo root: `import app`
sys.path.insert(0, _HERE)                    # sibling script: gold_set_eval constants

import argparse
import json
import logging
from typing import Any, Dict, Iterable, List, Optional

from gold_set_eval import DIMS, DIMS_SCALED, MAE_BAR, MIN_N, _bar_for  # noqa: E402 — read-only

logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)

DEFAULT_GOLD = os.path.join(os.path.dirname(_HERE), "gold_set.json")


def _is_label(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def load_gold(path: str) -> List[Dict[str, Any]]:
    with open(path, encoding="utf-8") as f:
        rows = json.load(f)
    if not isinstance(rows, list):
        raise ValueError(f"{path}: expected a JSON list of {{call_id, labels}} rows")
    return [r for r in rows if isinstance(r, dict) and r.get("call_id") and not str(r["call_id"]).startswith("<")]


def coverage(gold: List[Dict[str, Any]]) -> Dict[str, Any]:
    slots = len(gold) * len(DIMS)
    labelled_slots = sum(1 for r in gold for d in DIMS if _is_label((r.get("labels") or {}).get(d)))
    labelled_calls = [r["call_id"] for r in gold if any(_is_label((r.get("labels") or {}).get(d)) for d in DIMS)]
    fully = [r["call_id"] for r in gold if all(_is_label((r.get("labels") or {}).get(d)) for d in DIMS)]
    return {
        "calls": len(gold),
        "slots": slots,
        "labelled_slots": labelled_slots,
        "labelled_calls": labelled_calls,
        "fully_labelled_calls": len(fully),
        "percent": round(100.0 * labelled_slots / slots, 1) if slots else 0.0,
    }


def stored_scores(call_ids: Iterable[str], db=None) -> Dict[str, Dict[str, Optional[float]]]:
    """{call_id: {dim: ai_score}} from the stored, completed analysis rows.
    Reads across tenants deliberately (the gold set is a labelling artefact,
    not a request) and never calls a provider."""
    ids = list(call_ids)
    if not ids:
        return {}
    from app.db.tenancy import INCLUDE_ALL_TENANTS
    from app.models import LeadAnalysis

    own = db is None
    if own:
        import app.database as app_database
        db = app_database.SessionLocal()
    try:
        rows = (
            db.query(LeadAnalysis)
            .execution_options(**{INCLUDE_ALL_TENANTS: True})
            .filter(LeadAnalysis.call_id.in_(ids), LeadAnalysis.status == "completed")
            .all()
        )
        out = {}
        for la in rows:
            deb = la.agent_debrief or {}
            out[la.call_id] = {d: deb.get(f"{d}_score") for d in DIMS}
        return out
    finally:
        if own:
            db.close()


def evaluate(gold: List[Dict[str, Any]], ai_scores: Dict[str, Dict[str, Optional[float]]],
             min_n: int = 1) -> Dict[str, Any]:
    """Per-dimension MAE of stored AI scores vs human labels.

    Same arithmetic and bar as gold_set_eval (MAE <= 3.0 on a 0-20 scale,
    scaled for punctuality's 0-10). A dimension FAILS when it has at least
    `min_n` labelled pairs and its MAE is over the bar; `validated` needs the
    promotion bar too (n >= MIN_N) and is reported for information only —
    promotion itself is gold_set_eval --write, by a human.
    """
    pairs: Dict[str, List[tuple]] = {d: [] for d in DIMS}
    missing: List[str] = []
    for row in gold:
        labels = row.get("labels") or {}
        if not any(_is_label(labels.get(d)) for d in DIMS):
            continue
        ai = ai_scores.get(row["call_id"])
        if not ai:
            missing.append(row["call_id"])
            continue
        for d in DIMS:
            h, a = labels.get(d), ai.get(d)
            if _is_label(h) and _is_label(a):
                pairs[d].append((float(h), float(a)))

    dims: Dict[str, Dict[str, Any]] = {}
    failed: List[str] = []
    for d, scale in DIMS_SCALED:
        ps = pairs[d]
        n = len(ps)
        bar = _bar_for(d)
        if n == 0:
            dims[d] = {"n": 0, "mae": None, "bar": bar, "scale": scale, "status": "no_data"}
            continue
        mae = round(sum(abs(h - a) for h, a in ps) / n, 2)
        if mae > bar and n >= min_n:
            status = "fail"
            failed.append(d)
        elif mae > bar:
            status = "over_bar_small_n"
        elif n >= MIN_N:
            status = "validated"
        else:
            status = "pass_small_n"
        dims[d] = {"n": n, "mae": mae, "bar": bar, "scale": scale, "status": status}
    return {"dimensions": dims, "failed": failed, "missing_analysis": missing, "min_n": min_n,
            "promotion_min_n": MIN_N, "mae_bar": MAE_BAR}


def run(argv: Optional[List[str]] = None, db=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--gold", default=DEFAULT_GOLD, help="gold set JSON (default: repo-root gold_set.json)")
    ap.add_argument("--min-n", type=int, default=1,
                    help="labelled pairs a dimension needs before an over-bar MAE fails the run (default 1)")
    ap.add_argument("--json", action="store_true", help="print the report as JSON")
    args = ap.parse_args(argv)

    if not os.path.exists(args.gold):
        print(f"eval-smoke: {args.gold} not found — no gold set to check. "
              f"Run scripts/gold_set_prepare.py to create one.")
        return 0

    gold = load_gold(args.gold)
    cov = coverage(gold)
    report: Dict[str, Any] = {"gold": args.gold, "coverage": cov, "evaluation": None}

    if cov["labelled_slots"] == 0:
        report["verdict"] = "no_labels"
    else:
        ai = stored_scores(cov["labelled_calls"], db=db)
        report["evaluation"] = evaluate(gold, ai, min_n=args.min_n)
        report["verdict"] = "fail" if report["evaluation"]["failed"] else "ok"

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        _print(report)
    return 1 if report["verdict"] == "fail" else 0


def _print(report: Dict[str, Any]) -> None:
    cov = report["coverage"]
    print("=" * 72)
    print(f"EVAL SMOKE  {report['gold']}")
    print("=" * 72)
    print(f"label coverage: {cov['labelled_slots']}/{cov['slots']} slots ({cov['percent']}%)  "
          f"— {cov['fully_labelled_calls']}/{cov['calls']} calls fully labelled")
    ev = report["evaluation"]
    if ev is None:
        print("\nNo labels yet: nothing to evaluate. Every dimension stays `beta` until two raters")
        print("label the worksheet (docs/AI_OPERATIONS.md). Exit 0.")
        return
    if ev["missing_analysis"]:
        print(f"\n{len(ev['missing_analysis'])} labelled call(s) have no stored completed analysis in this "
              f"database and were skipped (point DATABASE_URL at the database that holds them):")
        for cid in ev["missing_analysis"][:10]:
            print(f"   - {cid}")
    print(f"\n{'dimension':22} {'n':>4} {'MAE':>6} {'bar':>5}  status")
    print("-" * 72)
    for d, row in ev["dimensions"].items():
        mae = f"{row['mae']:.2f}" if row["mae"] is not None else "-"
        print(f"{d:22} {row['n']:>4} {mae:>6} {row['bar']:>5.1f}  {row['status']}")
    print()
    if ev["failed"]:
        print(f"FAIL: {', '.join(ev['failed'])} over the MAE bar with n >= {ev['min_n']}. "
              f"A prompt or model change moved these; do not promote. Exit 1.")
    else:
        print(f"OK: no labelled dimension over its bar (n >= {ev['min_n']}). "
              f"Promotion to `validated` needs n >= {ev['promotion_min_n']}: `python scripts/gold_set_eval.py --write`.")


if __name__ == "__main__":
    sys.exit(run())
