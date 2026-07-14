#!/usr/bin/env python3
"""
calibration.py -- a paper-trading calibration tracker for prediction markets.

The whole point: BEFORE betting real money, log every prediction with the
probability you assigned AND the market's price at the time. Later, resolve it
(did it happen? yes/no). Then this tool tells you:

  1. Are you calibrated? (when you say 70%, does it happen ~70% of the time?)
  2. Are you actually beating the market, or just riding its price?
  3. What's your net edge after fees?

If you can't beat the market on PAPER over a full season, you have no business
betting cash. This file is that honest gate.

No dependencies required. Data is stored in a local JSON file.

Usage:
  python calibration.py add   --id bb26-wk3-evict-bob --p 0.85 --mkt 0.70 --note "feeds show 6-1 vote"
  python calibration.py resolve --id bb26-wk3-evict-bob --outcome yes
  python calibration.py report
  python calibration.py list
"""

import argparse
import json
import math
import os
import sys
from datetime import datetime, timezone

DATA_FILE = os.environ.get("CALIB_FILE", "predictions.json")

# Kalshi-style fee assumption per contract side, as a fraction of stake.
# Adjust to your venue. This is only used to estimate NET edge.
DEFAULT_FEE = 0.01


# ---------- storage ----------

def load():
    if not os.path.exists(DATA_FILE):
        return []
    with open(DATA_FILE) as f:
        return json.load(f)


def save(rows):
    with open(DATA_FILE, "w") as f:
        json.dump(rows, f, indent=2)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------- commands ----------

def cmd_add(args):
    rows = load()
    if any(r["id"] == args.id for r in rows):
        sys.exit(f"error: id '{args.id}' already exists. Pick a unique id.")
    if not (0.0 < args.p < 1.0):
        sys.exit("error: --p must be strictly between 0 and 1 (avoid 0/1, they blow up log loss).")
    if not (0.0 < args.mkt < 1.0):
        sys.exit("error: --mkt must be strictly between 0 and 1.")
    rows.append({
        "id": args.id,
        "p": args.p,            # YOUR probability the event happens (yes)
        "mkt": args.mkt,        # market implied probability at time of logging
        "note": args.note or "",
        "logged_at": now(),
        "outcome": None,        # filled in later: 1 = happened, 0 = didn't
        "resolved_at": None,
    })
    save(rows)
    print(f"logged '{args.id}': you={args.p:.2f}  market={args.mkt:.2f}  edge={args.p - args.mkt:+.2f}")


def cmd_resolve(args):
    rows = load()
    for r in rows:
        if r["id"] == args.id:
            if r["outcome"] is not None:
                sys.exit(f"error: '{args.id}' already resolved.")
            r["outcome"] = 1 if args.outcome.lower() in ("yes", "y", "1", "true") else 0
            r["resolved_at"] = now()
            save(rows)
            print(f"resolved '{args.id}': outcome={'YES' if r['outcome'] else 'NO'}")
            return
    sys.exit(f"error: no prediction with id '{args.id}'.")


def cmd_list(args):
    rows = load()
    if not rows:
        print("no predictions logged yet.")
        return
    for r in rows:
        status = "PENDING" if r["outcome"] is None else ("YES" if r["outcome"] else "NO")
        print(f"{r['id']:<28} you={r['p']:.2f}  mkt={r['mkt']:.2f}  edge={r['p']-r['mkt']:+.2f}  [{status}]  {r['note']}")


def brier(preds):
    # mean squared error of probability vs outcome; lower is better. 0 is perfect, 0.25 is coin-flip.
    return sum((r["p"] - r["outcome"]) ** 2 for r in preds) / len(preds)


def log_loss(preds):
    # penalizes confident wrongness hard; lower is better.
    total = 0.0
    for r in preds:
        p = min(max(r["p"], 1e-9), 1 - 1e-9)
        total += -(r["outcome"] * math.log(p) + (1 - r["outcome"]) * math.log(1 - p))
    return total / len(preds)


def reliability_table(preds, bins=5):
    """Group predictions by confidence bucket and compare predicted vs actual."""
    buckets = [[] for _ in range(bins)]
    for r in preds:
        idx = min(int(r["p"] * bins), bins - 1)
        buckets[idx].append(r)
    lines = []
    lines.append("  bucket        n   you say   actually   diff")
    lines.append("  " + "-" * 46)
    for i, b in enumerate(buckets):
        lo, hi = i / bins, (i + 1) / bins
        if not b:
            lines.append(f"  {lo:.1f}-{hi:.1f}       0      --         --       --")
            continue
        avg_p = sum(x["p"] for x in b) / len(b)
        actual = sum(x["outcome"] for x in b) / len(b)
        diff = actual - avg_p
        bar = "#" * round(actual * 20)
        lines.append(f"  {lo:.1f}-{hi:.1f}   {len(b):>4}    {avg_p:.2f}      {actual:.2f}    {diff:+.2f}  {bar}")
    return "\n".join(lines)


def cmd_report(args):
    rows = load()
    resolved = [r for r in rows if r["outcome"] is not None]
    if not resolved:
        print("no resolved predictions yet -- resolve some before reporting.")
        return

    n = len(resolved)
    print(f"\n=== CALIBRATION REPORT ({n} resolved predictions) ===\n")

    # Core scores
    print(f"Brier score : {brier(resolved):.4f}   (0 perfect, 0.25 = coin flip, lower better)")
    print(f"Log loss    : {log_loss(resolved):.4f}   (lower better)")

    # The critical comparison: YOU vs THE MARKET on the same events.
    # If the market's Brier is lower than yours, the market predicts better than you.
    mkt_view = [{"p": r["mkt"], "outcome": r["outcome"]} for r in resolved]
    your_brier = brier(resolved)
    mkt_brier = brier(mkt_view)
    print(f"\nYou vs Market (same events):")
    print(f"  your Brier   : {your_brier:.4f}")
    print(f"  market Brier : {mkt_brier:.4f}")
    if your_brier < mkt_brier:
        print(f"  --> you are BEATING the market by {mkt_brier - your_brier:.4f}. Real (paper) edge.")
    else:
        print(f"  --> the market is beating you by {your_brier - mkt_brier:.4f}. Do NOT bet real money yet.")

    # Reliability
    print("\nReliability (are you calibrated?):")
    print(reliability_table(resolved, bins=args.bins))

    # Net edge simulation on trades where you disagreed enough to act.
    fee = args.fee
    threshold = args.threshold
    acted = [r for r in resolved if abs(r["p"] - r["mkt"]) >= threshold]
    if acted:
        # Simple model: bet 1 unit on your side each time. Payoff at $1 resolution market.
        # If you bet YES at market price m and it resolves yes, you gain (1-m); if no, you lose m. Minus fee.
        pnl = 0.0
        wins = 0
        for r in acted:
            bet_yes = r["p"] > r["mkt"]
            m = r["mkt"]
            if bet_yes:
                gain = (1 - m) if r["outcome"] == 1 else -m
            else:
                gain = m if r["outcome"] == 0 else -(1 - m)
            gain -= fee
            pnl += gain
            wins += 1 if gain > 0 else 0
        print(f"\nPaper P&L on {len(acted)} trades (|edge| >= {threshold}, fee={fee}/trade):")
        print(f"  win rate : {wins/len(acted):.0%}")
        print(f"  net units: {pnl:+.2f}   (avg {pnl/len(acted):+.3f} per trade)")
        if pnl <= 0:
            print("  --> not profitable after fees. Edge too small or miscalibrated.")
    else:
        print(f"\nNo trades cleared the |edge| >= {threshold} threshold. (Nothing to bet on.)")

    print()


def main():
    ap = argparse.ArgumentParser(description="Paper-trading calibration tracker for prediction markets.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("add", help="log a new prediction (before it resolves)")
    a.add_argument("--id", required=True, help="unique id, e.g. bb26-wk3-evict-bob")
    a.add_argument("--p", type=float, required=True, help="YOUR probability of YES (0-1)")
    a.add_argument("--mkt", type=float, required=True, help="market implied probability at log time (0-1)")
    a.add_argument("--note", help="why you think this")
    a.set_defaults(func=cmd_add)

    r = sub.add_parser("resolve", help="record the real outcome")
    r.add_argument("--id", required=True)
    r.add_argument("--outcome", required=True, help="yes / no")
    r.set_defaults(func=cmd_resolve)

    sub.add_parser("list", help="list all predictions").set_defaults(func=cmd_list)

    rep = sub.add_parser("report", help="calibration + edge report")
    rep.add_argument("--bins", type=int, default=5, help="reliability buckets (default 5)")
    rep.add_argument("--fee", type=float, default=DEFAULT_FEE, help="fee per trade as fraction (default 0.01)")
    rep.add_argument("--threshold", type=float, default=0.05,
                     help="min |your_p - market| to count as a trade (default 0.05)")
    rep.set_defaults(func=cmd_report)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
