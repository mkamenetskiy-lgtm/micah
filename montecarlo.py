#!/usr/bin/env python3
"""
montecarlo.py -- simulate the whole season instead of assuming a formula.

coherence.py links elimination odds to winner odds through a single exponent k.
That's one assumption doing a lot of work. This tool replaces it with a
simulation:

  1. Treat each player's "eliminated next" market price as a WEAKNESS WEIGHT.
  2. Play out the season: each round, eliminate exactly one remaining player,
     chosen with probability proportional to their weakness weight.
  3. Repeat until one player remains -- that's the winner.
  4. Run ~50,000 seasons and count how often each player wins, and how often
     they make the final 3.

Nice property: ROUND ONE of the simulation reproduces the elimination market
exactly by construction (weights are proportional to the market's own p_elim).
Everything downstream -- win odds, final-3 odds -- is DERIVED from that sharp
market rather than assumed via a formula.

Compounding is the point: a player who's safe every single week doesn't just
get one small boost, they multiply survival across every elimination they must
outlast. That's why the sim tends to favor safe players MORE than the simple
k-exponent model does.

ASSUMPTIONS (printed in the output too):
  * weakness is CONSTANT across weeks (no alliances, comp phases, momentum)
  * last one standing wins (no jury vote / finale twist)
Calibrate against past seasons before trusting it -- and log every call in
calibration.py either way.

Input: same field.json as coherence.py -- list of {"name", "p_elim", "p_win"}.

No dependencies. Usage:
  python montecarlo.py run field.json
  python montecarlo.py run field.json --sims 100000 --final-n 3 --seed 42
"""

import argparse
import json
import math
import random
import sys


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


def weighted_pick(indices, weights, rng):
    """Pick one index with probability proportional to its weight."""
    total = sum(weights[i] for i in indices)
    x = rng.random() * total
    acc = 0.0
    for i in indices:
        acc += weights[i]
        if x <= acc:
            return i
    return indices[-1]  # float-rounding fallback


def simulate(field, sims, final_n, seed, drift=0.0, jury=0.0):
    rng = random.Random(seed)
    n = len(field)
    weakness = [p["p_elim"] for p in field]

    win_count = [0] * n
    final_count = [0] * n

    for _ in range(sims):
        alive = list(range(n))
        w = weakness[:] if drift > 0 else weakness
        final_set = None
        while len(alive) > 1:
            if len(alive) == final_n:
                final_set = alive[:]
                for i in final_set:
                    final_count[i] += 1
            out = weighted_pick(alive, w, rng)
            alive.remove(out)
            if drift > 0:
                for i in alive:
                    w[i] *= math.exp(rng.gauss(0, drift))
        champ = alive[0]
        if jury > 0 and final_set and rng.random() < jury:
            champ = rng.choice(final_set)
        win_count[champ] += 1

    # Edge case: if the starting field is already <= final_n, everyone makes it.
    if n <= final_n:
        final_count = [sims] * n

    return win_count, final_count


def se(p, sims):
    """Standard error of a simulated proportion."""
    return math.sqrt(max(p * (1 - p), 0.0) / sims)


def run(field, sims, final_n, seed, band, drift=0.0, jury=0.0):
    n = len(field)
    win_count, final_count = simulate(field, sims, final_n, seed, drift=drift, jury=jury)

    sum_win = sum(p["p_win"] for p in field)
    sum_elim = sum(p["p_elim"] for p in field)

    print(f"\n=== MONTE CARLO SEASON SIM ({n} players, {sims:,} runs, seed={seed}, "
          f"drift={drift:g}, jury={jury:g}) ===\n")
    print("Weakness weights taken from the 'eliminated next' market. Round one of")
    print("the sim reproduces that market by construction; win and final-{0} odds".format(final_n))
    print("are derived from it, not assumed.\n")

    print("Field totals (overround stripped before comparing):")
    print(f"  sum P(win)        = {sum_win:.2f}")
    print(f"  sum P(eliminated) = {sum_elim:.2f}\n")

    # --- Level 2 (upgraded): simulated WIN odds vs market ---
    print(f"Level 2 -- simulated win prob vs market:")
    print(f"  {'name':<6} {'mkt_win':>8} {'sim_win':>8} {'±':>6} {'edge':>8}   signal")
    print("  " + "-" * 56)
    rows = []
    for i, p in enumerate(field):
        sim_p = win_count[i] / sims
        fair_mkt = p["p_win"] / sum_win
        rows.append((sim_p - fair_mkt, p["name"], fair_mkt, sim_p, se(sim_p, sims)))
    for edge, name, fm, sp, err in sorted(rows, key=lambda x: -x[0]):
        if edge > band:
            sig = "BACK (market underrates)"
        elif edge < -band:
            sig = "FADE (market overrates)"
        else:
            sig = "fair"
        print(f"  {name:<6} {fm:>7.1%} {sp:>8.1%} {err:>6.1%} {edge:>+8.2f}   {sig}")

    # --- Level 3: final-N odds, free from the same simulation ---
    print(f"\nLevel 3 -- makes final {final_n} (derived from the same runs):")
    print(f"  {'name':<6} {'sim_final':>10} {'±':>6}", end="")
    has_mkt_final = all("p_final" in p for p in field)
    if has_mkt_final:
        sum_final = sum(p["p_final"] for p in field)
        print(f" {'mkt_final':>10} {'edge':>8}   signal")
    else:
        print("   (add 'p_final' to field.json to compare vs a market)")
    print("  " + "-" * (56 if has_mkt_final else 28))
    rows3 = []
    for i, p in enumerate(field):
        sim_f = final_count[i] / sims
        rows3.append((sim_f, p, se(sim_f, sims)))
    for sim_f, p, err in sorted(rows3, key=lambda x: -x[0]):
        line = f"  {p['name']:<6} {sim_f:>9.1%} {err:>6.1%}"
        if has_mkt_final:
            fair_f = p["p_final"] * final_n / sum_final  # normalize: final-N probs sum to N
            edge = sim_f - fair_f
            if edge > band:
                sig = "BACK"
            elif edge < -band:
                sig = "FADE"
            else:
                sig = "fair"
            line += f" {fair_f:>9.1%} {edge:>+8.2f}   {sig}"
        print(line)

    print("\n  ± is simulation noise (1 standard error). If an edge is much bigger")
    print("  than ±, it's real model signal, not randomness.")
    print("\n  CAVEATS: with drift=0 and jury=0 this assumes constant weakness and")
    print("  the last one standing wins. Real shows have alliances, comp phases, and")
    print("  jury votes that break both. Treat this as a baseline; the honest test is")
    print("  logging these calls in calibration.py over a season.\n")


def main():
    ap = argparse.ArgumentParser(description="Monte Carlo season simulator for elimination markets.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="simulate a field.json")
    r.add_argument("path", help="path to field.json (same format as coherence.py)")
    r.add_argument("--sims", type=int, default=50000, help="number of simulated seasons (default 50000)")
    r.add_argument("--final-n", type=int, default=3, help="size of 'final N' to track (default 3)")
    r.add_argument("--seed", type=int, default=1, help="RNG seed for reproducibility (default 1)")
    r.add_argument("--band", type=float, default=0.04, help="edge threshold for BACK/FADE (default 0.04)")
    r.add_argument("--drift", type=float, default=0.0,
                   help="weekly weakness drift sigma; calibrate with backtest.py --drift-grid (default 0)")
    r.add_argument("--jury", type=float, default=0.0,
                   help="prob winner is drawn from the final N instead of last standing; calibrate with backtest.py --jury-grid (default 0)")

    args = ap.parse_args()
    run(load_field(args.path), args.sims, args.final_n, args.seed, args.band, args.drift, args.jury)


if __name__ == "__main__":
    main()
