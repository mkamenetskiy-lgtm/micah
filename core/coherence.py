#!/usr/bin/env python3
"""
coherence.py -- find mispricings BETWEEN related markets on the same event.

The idea: on an elimination show there are several markets that are logically
linked -- "eliminated next", "wins overall", etc. Different crowds bet each one,
so they drift out of sync. The weekly-elimination market tends to be SHARP
(feed-watchers, fresh info); the season-winner market tends to be STALE (casuals
who picked a favorite in week 1). This tool pulls the sharp info from the
elimination market into the stale winner market to find who's mispriced.

It gives you TWO levels of signal:

  1. HARD BOUND (no assumptions): you can't win if you're eliminated next, so
     P(win) must be <= 1 - P(eliminated next). Any violation is a pure logical
     inconsistency -- a real arbitrage if you can actually place both bets.

  2. MODEL SIGNAL (assumptions inside): infer each player's relative "strength"
     from their elimination odds, derive what their WIN odds *should* be, and
     compare to the market's actual winner price. Gaps = fade / back candidates.

Input is a JSON file: a list of {"name", "p_elim", "p_win"} where
  p_elim = market prob this player is eliminated in the NEXT elimination
  p_win  = market prob this player WINS the whole thing

No dependencies. Usage:
  python coherence.py sample > field.json     # write an example to edit
  python coherence.py check field.json
  python coherence.py check field.json --k 1.5   # tune the strength exponent
"""

import argparse
import json
import sys


SAMPLE = [
    # name,            eliminated-next,  wins-overall  (market implied probs)
    {"name": "Ava",    "p_elim": 0.05,   "p_win": 0.30},   # safe & fan favorite
    {"name": "Ben",    "p_elim": 0.08,   "p_win": 0.12},   # safe but underrated to win?
    {"name": "Cleo",   "p_elim": 0.10,   "p_win": 0.22},
    {"name": "Dax",    "p_elim": 0.15,   "p_win": 0.18},
    {"name": "Eli",    "p_elim": 0.22,   "p_win": 0.10},
    {"name": "Fern",   "p_elim": 0.40,   "p_win": 0.08},   # on the block AND still 8% to win??
]


def load_field(path):
    with open(path) as f:
        field = json.load(f)
    for p in field:
        for key in ("name", "p_elim", "p_win"):
            if key not in p:
                sys.exit(f"error: entry missing '{key}': {p}")
        if not (0 < p["p_elim"] < 1) or not (0 < p["p_win"] < 1):
            sys.exit(f"error: probabilities must be strictly 0-1: {p}")
    return field


def check(field, k):
    n = len(field)
    sum_win = sum(p["p_win"] for p in field)
    sum_elim = sum(p["p_elim"] for p in field)

    print(f"\n=== CROSS-MARKET COHERENCE ({n} players) ===\n")

    # --- Field-level sanity: do the markets even sum to 1? ---
    print("Field totals (should each be ~1.00 for one winner / one elimination):")
    print(f"  sum P(win)          = {sum_win:.2f}   (overround {(sum_win-1)*100:+.0f}%)")
    print(f"  sum P(eliminated)   = {sum_elim:.2f}   (overround {(sum_elim-1)*100:+.0f}%)")
    print("  overround is the market's margin + sloppiness; normalize it out below.\n")

    # --- Level 1: HARD LOGICAL BOUND (no assumptions) ---
    print("Level 1 -- hard bound  P(win) <= 1 - P(eliminated next):")
    any_violation = False
    for p in field:
        cap = 1 - p["p_elim"]
        if p["p_win"] > cap + 1e-9:
            any_violation = True
            print(f"  !! {p['name']:<6} VIOLATION: win {p['p_win']:.2f} > cap {cap:.2f}  "
                  f"(overpriced to win by at least {p['p_win']-cap:.2f}) -> FADE the winner bet")
    if not any_violation:
        print("  no hard violations. (Bound holds; move to the model signal.)")
    print()

    # --- Level 2: MODEL SIGNAL ---
    # Infer relative strength from elimination odds. Low p_elim = strong = safe.
    # Model: P(win) should be proportional to p_elim^(-k). k controls how strongly
    # "safe this week" translates into "wins the season". k is an ASSUMPTION --
    # calibrate it on past seasons (feed results into calibration.py).
    raw = [p["p_elim"] ** (-k) for p in field]
    tot = sum(raw)
    model_win = [r / tot for r in raw]

    # Normalize the market's winner prices so we compare like-with-like (strip overround).
    fair_market_win = [p["p_win"] / sum_win for p in field]

    print(f"Level 2 -- model win prob vs market (strength exponent k={k}):")
    print(f"  {'name':<6} {'mkt_win':>8} {'model_win':>10} {'edge':>8}   signal")
    print("  " + "-" * 52)
    rows = []
    for p, mw, fm in zip(field, model_win, fair_market_win):
        edge = mw - fm  # model thinks higher than market -> market underrates -> BACK
        rows.append((edge, p["name"], fm, mw))
    for edge, name, fm, mw in sorted(rows, key=lambda x: -x[0]):
        if edge > 0.04:
            sig = "BACK (market underrates)"
        elif edge < -0.04:
            sig = "FADE (market overrates)"
        else:
            sig = "fair"
        print(f"  {name:<6} {fm:>7.0%} {mw:>10.0%} {edge:>+8.2f}   {sig}")

    print("\n  Reading it: 'model_win' is what the winner price SHOULD be if you")
    print("  trust the (sharper) elimination market. Big +edge = the stale winner")
    print("  market hasn't caught up -> back them. Big -edge = lottery-ticket")
    print("  longshot the casuals overpay for -> fade them.\n")
    print("  CAVEAT: k is an assumption. Log these calls in calibration.py across a")
    print("  season and check the 'You vs Market' line before trusting real money.\n")


def main():
    ap = argparse.ArgumentParser(description="Cross-market coherence checker for elimination markets.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("sample", help="print an example field.json you can edit")

    c = sub.add_parser("check", help="analyze a field.json")
    c.add_argument("path", help="path to field.json")
    c.add_argument("--k", type=float, default=1.0,
                   help="strength exponent linking elim odds -> win odds (default 1.0)")

    args = ap.parse_args()
    if args.cmd == "sample":
        print(json.dumps(SAMPLE, indent=2))
    elif args.cmd == "check":
        check(load_field(args.path), args.k)


if __name__ == "__main__":
    main()
