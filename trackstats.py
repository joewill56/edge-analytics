"""Honest performance statistics for settled predictions (pure functions, no database).

Each prediction is a dict: prob (0-1), won (bool), date (YYYY-MM-DD), league, market, version.
Several predictions can come from the same match, so they are not fully independent.
"""
import math
from collections import defaultdict
from datetime import datetime, timedelta

BINS = [(0.0, 0.5), (0.5, 0.6), (0.6, 0.7), (0.7, 0.8), (0.8, 0.9), (0.9, 1.0001)]
MIN_JUDGE = 30   # fewer settled predictions than this: no conclusions
MIN_GROUP = 20   # smallest group we are willing to name as "best" or "worst"


def _r(x, n=4):
    return None if x is None else round(x, n)


def block(preds):
    n = len(preds)
    if not n:
        return {"n": 0, "wins": 0, "hit": None, "expected": None, "brier": None, "logloss": None}
    wins = sum(1 for p in preds if p["won"])
    brier = sum((p["prob"] - (1 if p["won"] else 0)) ** 2 for p in preds) / n
    clip = lambda x: min(max(x, 1e-6), 1 - 1e-6)
    ll = -sum(math.log(clip(p["prob"]) if p["won"] else 1 - clip(p["prob"])) for p in preds) / n
    return {"n": n, "wins": wins, "hit": _r(wins / n), "expected": _r(sum(p["prob"] for p in preds) / n),
            "brier": _r(brier), "logloss": _r(ll)}


def calibration(preds):
    out = []
    for lo, hi in BINS:
        sub = [p for p in preds if lo <= p["prob"] < hi]
        if sub:
            b = block(sub)
            out.append({"lo": lo, "hi": min(hi, 1.0), "n": b["n"], "avg_pred": b["expected"], "hit": b["hit"]})
    return out


def grouped(preds, keyfn):
    groups = defaultdict(list)
    for p in preds:
        groups[keyfn(p)].append(p)
    rows = [{"name": k, **block(v)} for k, v in groups.items() if k]
    return sorted(rows, key=lambda r: -r["n"])


def _monday(date_str):
    d = datetime.strptime(date_str, "%Y-%m-%d")
    return (d - timedelta(days=d.weekday())).strftime("%Y-%m-%d")


def weekly(preds, weeks=12):
    groups = defaultdict(list)
    for p in preds:
        groups[_monday(p["date"])].append(p)
    rows = [{"week": w, **block(v)} for w, v in sorted(groups.items())]
    return rows[-weeks:]


def _pts(x):
    return f"{x * 100:+.1f}"


def insights(overall, calib, leagues, markets, trend, first_date):
    """Plain-language findings, generated only from the numbers (never invented)."""
    n = overall["n"]
    notes = []
    if n < MIN_JUDGE:
        notes.append(f"Only {n} settled prediction{'s' if n != 1 else ''} so far"
                     + (f" (since {first_date})" if first_date else "")
                     + f". That is too few to judge accuracy: treat every figure below as early, not as proof.")
        return notes
    gap = overall["hit"] - overall["expected"]
    base = f"Across {n} settled predictions, {overall['hit'] * 100:.0f}% were right while the model expected {overall['expected'] * 100:.0f}%."
    if abs(gap) <= 0.04:
        notes.append(base + " That is close to what the model expected.")
    elif gap < 0:
        notes.append(base + f" The model has been over-confident by about {abs(gap) * 100:.0f} points.")
    else:
        notes.append(base + f" The model has done {gap * 100:.0f} points better than it expected.")
    if n < 100:
        notes.append("This is still a small sample (under 100). Results can swing a lot from week to week.")
    sized = [c for c in calib if c["n"] >= MIN_GROUP]
    if sized:
        c = max(sized, key=lambda c: abs(c["hit"] - c["avg_pred"]))
        notes.append(f"Predictions rated {c['lo'] * 100:.0f}-{c['hi'] * 100:.0f}% came true {c['hit'] * 100:.0f}% of the time "
                     f"(expected about {c['avg_pred'] * 100:.0f}%, {c['n']} predictions). This is the band furthest from expectation.")
    for label, rows in (("league", leagues), ("market", markets)):
        ok = [r for r in rows if r["n"] >= MIN_GROUP]
        if len(ok) >= 2:
            best = max(ok, key=lambda r: r["hit"] - r["expected"])
            worst = min(ok, key=lambda r: r["hit"] - r["expected"])
            notes.append(f"By {label}: strongest is {best['name']} ({_pts(best['hit'] - best['expected'])} points vs expected, {best['n']} predictions); "
                         f"weakest is {worst['name']} ({_pts(worst['hit'] - worst['expected'])} points, {worst['n']}).")
    if len(trend) >= 6:
        recent, earlier = trend[-3:], trend[:-3]
        rn, en = sum(w["n"] for w in recent), sum(w["n"] for w in earlier)
        if rn >= MIN_GROUP and en >= MIN_GROUP:
            rh = sum(w["wins"] for w in recent) / rn
            eh = sum(w["wins"] for w in earlier) / en
            notes.append(f"Last 3 weeks: {rh * 100:.0f}% right ({rn} predictions) versus {eh * 100:.0f}% before ({en}).")
    return notes
