#!/usr/bin/env python3
"""
backtest.py -- test the models against PAST SEASONS before trusting them.

montecarlo.py assumes constant weakness + last-one-standing. coherence.py
assumes a single exponent k. Both are guesses until they're scored against
seasons that actually happened. This tool does that:

  1. Load one or more historical seasons: weekly snapshots of the field
     (each player's elim-market price, optionally their winner price),
     who was actually eliminated each week, and who eventually won.
  2. From EVERY weekly snapshot, replay the Monte Carlo forward and record
     what it said each player's win / final-3 chances were at that moment.
  3. Score those against what really happened (log loss + Brier), and compare
     against three rivals on the exact same snapshots:
       - the k-model from coherence.py, across a grid of k (=> best k falls out)
       - the market's own winner prices (the opponent that matters)
       - a uniform "know-nothing" baseline (the floor)

Scoring notes (honesty section):
  * Winner scoring: each snapshot contributes -log P_model(actual winner).
    One season has ONE winner, so winner-loss is noisy on few seasons.
  * Final-3 scoring: every player in every snapshot is a resolved yes/no
    (did they make final 3?), so it has far more data points per season.
    Trust the final-3 comparison before the winner comparison on small data.
  * All models are scored on the SAME snapshots, so "fewer players late in
    the season makes it easier" cancels out in the comparison.
  * Beating the uniform baseline is table stakes. Beating the MARKET is the
    only line that pays.

Season JSON format (list of seasons):
[
  {
    "season": "BB26",
    "winner": "Ava",
    "weeks": [
      {
        "week": 1,
        "players": [
          {"name": "Ava",  "p_elim": 0.05, "p_win": 0.30},   # p_win optional
          {"name": "Fern", "p_elim": 0.40, "p_win": 0.08}
        ],
        "eliminated": "Fern"
      }
    ]
  }
]

No dependencies. Usage:
  python backtest.py synth --seasons 12 --players 10 > history.json   # fake data to validate machinery
  python backtest.py run history.json
  python backtest.py run history.json --sims 20000 --k-grid 0.25 3.0 0.25
  python backtest.py synth --jury 0.5 --drift 0.3 ... # stress-test the assumptions
"""

import argparse
import json
import math
import random
import sys

FINAL_N = 3


# ---------- shared model bits (kept self-contained, house style) ----------

def mc_probs(names, weakness, sims, rng, final_n=FINAL_N, drift=0.0, jury=0.0):
    """Monte Carlo forward from a field: returns (P(win), P(final_n)) per name.
    Base model = montecarlo.py: eliminate one player per round with probability
    proportional to weakness; last one standing wins. Two calibratable knobs:
      drift : each round, every survivor's weakness multiplies by exp(N(0,drift)).
              0 = constant weakness. >0 widens long-horizon outcomes (humility).
      jury  : with this probability the winner is instead drawn uniformly from
              the final_n. 0 = pure last-one-standing.
    Both default to 0, reproducing the original model exactly."""
    n = len(names)
    idx = list(range(n))
    win = [0] * n
    fin = [0] * n
    if n <= final_n:
        fin = [sims] * n
    for _ in range(sims):
        alive = idx[:]
        w = weakness[:] if drift > 0 else weakness
        final_set = None
        while len(alive) > 1:
            if len(alive) == final_n:
                final_set = alive[:]
                for i in final_set:
                    fin[i] += 1
            pick = random.choices(range(len(alive)), weights=[w[i] for i in alive])[0]
            alive.pop(pick)
            if drift > 0:
                for i in alive:
                    w[i] *= math.exp(random.gauss(0, drift))
        champ = alive[0]
        if jury > 0 and final_set and random.random() < jury:
            champ = random.choice(final_set)
        win[champ] += 1
    return ([c / sims for c in win], [c / sims for c in fin])


def k_model_probs(weakness, k):
    """coherence.py's Level 2: P(win) proportional to p_elim^(-k)."""
    raw = [w ** (-k) for w in weakness]
    tot = sum(raw)
    return [r / tot for r in raw]


# ---------- scoring ----------

def clamp(p):
    return min(max(p, 1e-9), 1 - 1e-9)


def score_winner(probs_by_name, actual_winner):
    """Log loss contribution of one snapshot's winner prediction."""
    return -math.log(clamp(probs_by_name.get(actual_winner, 1e-9)))


def brier_multi(probs_by_name, actual_winner):
    return sum((p - (1.0 if nm == actual_winner else 0.0)) ** 2
               for nm, p in probs_by_name.items())


def score_final3(probs_by_name, final3_set):
    """Per-player binary Brier over 'makes final 3'. Returns (sum, count)."""
    s = 0.0
    for nm, p in probs_by_name.items():
        y = 1.0 if nm in final3_set else 0.0
        s += (p - y) ** 2
    return s, len(probs_by_name)


# ---------- season loading / reconstruction ----------

def load_seasons(path):
    with open(path) as f:
        seasons = json.load(f)
    for s in seasons:
        for key in ("season", "winner", "weeks"):
            if key not in s:
                sys.exit(f"error: season missing '{key}': {list(s.keys())}")
        for wk in s["weeks"]:
            for key in ("week", "players", "eliminated"):
                if key not in wk:
                    sys.exit(f"error: week missing '{key}' in season {s['season']}")
            for p in wk["players"]:
                if "name" not in p or "p_elim" not in p:
                    sys.exit(f"error: player entry needs name+p_elim: {p}")
                if not (0 < p["p_elim"] < 1):
                    sys.exit(f"error: p_elim must be strictly 0-1: {p}")
    return seasons


def final3_of(season):
    """Reconstruct the final-3 set if the data goes deep enough, else None."""
    for wk in season["weeks"]:
        names = [p["name"] for p in wk["players"]]
        if len(names) == FINAL_N:
            return set(names)
        if len(names) == FINAL_N + 1 and wk["eliminated"] in names:
            return set(names) - {wk["eliminated"]}
    return None


# ---------- the backtest ----------

def cmd_run(args):
    seasons = load_seasons(args.path)
    rng = random.Random(args.seed)
    random.seed(args.seed)

    k_lo, k_hi, k_step = args.k_grid
    k_values = []
    k = k_lo
    while k <= k_hi + 1e-9:
        k_values.append(round(k, 4))
        k += k_step

    # accumulators: model -> [sum_logloss, sum_brier, n_snapshots]
    mc_combos = [(d, j) for d in args.drift_grid for j in args.jury_grid]

    def mc_name(d, j):
        return f"mc d={d:g} j={j:g}"

    win_scores = {"market": [0.0, 0.0, 0], "uniform": [0.0, 0.0, 0]}
    f3_scores = {}
    for d, j in mc_combos:
        win_scores[mc_name(d, j)] = [0.0, 0.0, 0]
        f3_scores[mc_name(d, j)] = [0.0, 0]
    for kv in k_values:
        win_scores[f"k={kv}"] = [0.0, 0.0, 0]
    market_snapshots = 0
    total_snapshots = 0

    for season in seasons:
        winner = season["winner"]
        f3 = final3_of(season)
        for wk in season["weeks"]:
            players = wk["players"]
            if len(players) < 2:
                continue
            names = [p["name"] for p in players]
            weakness = [p["p_elim"] for p in players]
            total_snapshots += 1

            # Monte Carlo variants forward from this snapshot
            for d, j in mc_combos:
                nm = mc_name(d, j)
                mc_win, mc_f3 = mc_probs(names, weakness, args.sims, rng, drift=d, jury=j)
                mc_by = dict(zip(names, mc_win))
                win_scores[nm][0] += score_winner(mc_by, winner)
                win_scores[nm][1] += brier_multi(mc_by, winner)
                win_scores[nm][2] += 1
                if f3 is not None and len(players) > FINAL_N:
                    s, c = score_final3(dict(zip(names, mc_f3)), f3)
                    f3_scores[nm][0] += s
                    f3_scores[nm][1] += c

            # k-model grid (analytic, cheap)
            for kv in k_values:
                kp = dict(zip(names, k_model_probs(weakness, kv)))
                win_scores[f"k={kv}"][0] += score_winner(kp, winner)
                win_scores[f"k={kv}"][1] += brier_multi(kp, winner)
                win_scores[f"k={kv}"][2] += 1

            # market's own winner prices (only when present; overround stripped)
            if all("p_win" in p for p in players):
                tot = sum(p["p_win"] for p in players)
                mkt = {p["name"]: p["p_win"] / tot for p in players}
                win_scores["market"][0] += score_winner(mkt, winner)
                win_scores["market"][1] += brier_multi(mkt, winner)
                win_scores["market"][2] += 1
                market_snapshots += 1

            # uniform floor
            uni = {nm: 1.0 / len(names) for nm in names}
            win_scores["uniform"][0] += score_winner(uni, winner)
            win_scores["uniform"][1] += brier_multi(uni, winner)
            win_scores["uniform"][2] += 1

    if total_snapshots == 0:
        sys.exit("no usable snapshots found.")

    print(f"\n=== BACKTEST ({len(seasons)} seasons, {total_snapshots} weekly snapshots, "
          f"{args.sims:,} sims/snapshot, {len(mc_combos)} MC variants) ===\n")

    # --- winner scoring table (with final-3 Brier where the model produces one) ---
    print("Predicting the WINNER from every weekly snapshot (lower = better):")
    print(f"  {'model':<16} {'log loss':>10} {'Brier':>8} {'final3 Brier':>13}   n")
    print("  " + "-" * 58)
    ordered = []
    for name, (ll, br, n) in win_scores.items():
        if n == 0:
            continue
        f3b = ""
        if name in f3_scores and f3_scores[name][1] > 0:
            f3b = f"{f3_scores[name][0] / f3_scores[name][1]:.4f}"
        ordered.append((ll / n, br / n, f3b, n, name))
    for ll, br, f3b, n, name in sorted(ordered):
        tag = ""
        if name == "market":
            tag = "  <-- the opponent"
        if name == "uniform":
            tag = "  <-- the floor"
        if name == mc_name(0, 0):
            tag = "  <-- original constant-weakness sim"
        print(f"  {name:<16} {ll:>10.4f} {br:>8.4f} {f3b:>13}  {n:>3}{tag}")

    # best MC variant = the calibrated model
    mc_rows = [(ll, name) for ll, br, f3b, n, name in ordered if name.startswith("mc ")]
    if mc_rows:
        best_ll, best_name = min(mc_rows)
        print(f"\n  Best MC variant: {best_name} (log loss {best_ll:.4f}).")
        print("  Those are the calibrated --drift / --jury values for montecarlo.py.")
        if len(mc_combos) > 1:
            base = [ll for ll, nm2 in mc_rows if nm2 == mc_name(0, 0)]
            if base and best_name != mc_name(0, 0):
                print(f"  vs constant-weakness baseline: {base[0]:.4f} -> {best_ll:.4f} "
                      f"({base[0]-best_ll:+.4f} log-loss improvement)")

    # best k
    k_rows = [(ll, name) for ll, br, f3b, n, name in ordered if name.startswith("k=")]
    if k_rows:
        best_kll, best_kname = min(k_rows)
        print(f"\n  Best k on this data: {best_kname[2:]} (log loss {best_kll:.4f}) "
              f"-> coherence.py --k value.")

    # market comparison verdict (against the BEST mc variant -- that's the model you'd deploy)
    if market_snapshots > 0 and mc_rows:
        mk_ll = win_scores["market"][0] / win_scores["market"][2]
        best_ll, best_name = min(mc_rows)
        print(f"\n  Best sim vs market on winner: {'SIM WINS' if best_ll < mk_ll else 'MARKET WINS'} "
              f"({best_ll:.4f} vs {mk_ll:.4f}).")
        if best_ll < mk_ll:
            print("  The calibrated sim beats the winner market on this data.")
        else:
            print("  The winner market is sharper than every sim variant. No edge -- don't bet it.")
        print("  CAUTION: the best variant was PICKED on this same data. With few seasons")
        print("  that's overfitting risk -- hold out seasons or re-test on the next one")
        print("  before trusting the calibrated values.")
    elif market_snapshots == 0:
        print("\n  (No p_win in the data, so no market comparison. Add winner prices to score it.)")

    # --- sample-size honesty ---
    n_seasons = len(seasons)
    print(f"\n  Sample-size check: {n_seasons} season(s) = {n_seasons} winner outcome(s).")
    if n_seasons < 5:
        print("  That is NOT enough to trust winner-level conclusions. Final-3 Brier and")
        print("  the grid orderings are more stable; treat winner verdicts as anecdotes.")
    print()


# ---------- synthetic seasons: validate the machinery, stress the assumptions ----------

def cmd_synth(args):
    """Generate fake seasons under a KNOWN process so we can check the backtest
    does what it claims. Also lets us break the model's assumptions on purpose:
      --drift  : weakness drifts week to week (violates constant-weakness)
      --jury   : with prob j, winner is random among final 3 (violates last-one-standing)
    The synthetic 'winner market' is deliberately stale/flat -- that is the
    hypothesis we're encoding (casuals under-update). Real markets may be sharper;
    that's exactly what running this on REAL data will reveal."""
    rng = random.Random(args.seed)
    seasons = []
    for s in range(args.seasons):
        n = args.players
        names = [f"P{i+1:02d}" for i in range(n)]
        true_w = [rng.lognormvariate(0, 0.8) for _ in range(n)]
        alive = list(range(n))
        weeks = []
        week_no = 0
        while len(alive) > 1:
            week_no += 1
            # true elimination probs this week
            tot = sum(true_w[i] for i in alive)
            p_true = {i: true_w[i] / tot for i in alive}
            # market p_elim: sharp = true + small noise + overround
            noisy = {i: max(p_true[i] * math.exp(rng.gauss(0, args.elim_noise)), 1e-4) for i in alive}
            ntot = sum(noisy.values())
            over = 1.0 + args.overround
            p_elim_mkt = {i: min(noisy[i] / ntot * over, 0.98) for i in alive}
            # market p_win: STALE -- flattened toward uniform + noisy
            inv = {i: (1.0 / true_w[i]) ** args.stale_sharpness for i in alive}
            itot = sum(inv.values())
            p_win_raw = {i: (inv[i] / itot) * math.exp(rng.gauss(0, args.win_noise)) for i in alive}
            wtot = sum(p_win_raw.values())
            p_win_mkt = {i: max(min(p_win_raw[i] / wtot * over, 0.97), 0.01) for i in alive}

            eliminated = rng.choices(alive, weights=[true_w[i] for i in alive])[0]
            weeks.append({
                "week": week_no,
                "players": [{"name": names[i],
                             "p_elim": round(p_elim_mkt[i], 4),
                             "p_win": round(p_win_mkt[i], 4)} for i in alive],
                "eliminated": names[eliminated],
            })
            alive.remove(eliminated)
            if len(alive) == FINAL_N:
                final3_alive = alive[:]
            # weakness drift (breaks the constant-weakness assumption if > 0)
            if args.drift > 0:
                for i in alive:
                    true_w[i] *= math.exp(rng.gauss(0, args.drift))

        winner_idx = alive[0]
        # jury flip (breaks last-one-standing if > 0)
        if args.jury > 0 and rng.random() < args.jury and n > FINAL_N:
            winner_idx = rng.choice(list(final3_alive))
        seasons.append({"season": f"SYN{s+1:02d}", "winner": names[winner_idx], "weeks": weeks})

    json.dump(seasons, sys.stdout, indent=1)
    print(file=sys.stderr)
    print(f"generated {args.seasons} synthetic seasons "
          f"(players={args.players}, drift={args.drift}, jury={args.jury})", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(description="Backtest the elimination models against past seasons.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="score models against a seasons JSON file")
    r.add_argument("path")
    r.add_argument("--sims", type=int, default=20000, help="MC runs per snapshot (default 20000)")
    r.add_argument("--seed", type=int, default=1)
    r.add_argument("--k-grid", nargs=3, type=float, default=[0.5, 2.5, 0.5],
                   metavar=("LO", "HI", "STEP"), help="grid of k values to score (default 0.5 2.5 0.5)")
    r.add_argument("--drift-grid", nargs="+", type=float, default=[0.0],
                   help="drift values to grid-search (default: 0 only = constant weakness)")
    r.add_argument("--jury-grid", nargs="+", type=float, default=[0.0],
                   help="jury-vote probabilities to grid-search (default: 0 only = last-one-standing)")
    r.set_defaults(func=cmd_run)

    g = sub.add_parser("synth", help="generate synthetic seasons (writes JSON to stdout)")
    g.add_argument("--seasons", type=int, default=12)
    g.add_argument("--players", type=int, default=10)
    g.add_argument("--seed", type=int, default=1)
    g.add_argument("--elim-noise", type=float, default=0.10, help="market noise on p_elim (sharp market)")
    g.add_argument("--win-noise", type=float, default=0.35, help="market noise on p_win (stale market)")
    g.add_argument("--stale-sharpness", type=float, default=0.5,
                   help="how much of true strength the winner market prices in (1=perfectly sharp, 0=uniform)")
    g.add_argument("--overround", type=float, default=0.05)
    g.add_argument("--drift", type=float, default=0.0, help="weekly weakness drift sigma (0 = constant weakness)")
    g.add_argument("--jury", type=float, default=0.0, help="prob the winner is instead random among final 3")
    g.set_defaults(func=cmd_synth)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
