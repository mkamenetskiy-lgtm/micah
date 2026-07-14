# SPEC.md — edgewatch build plan

Goal: an unattended service that tracks niche elimination-show prediction
markets, ingests public spoiler info, computes my probabilities, and sends me
an alert with evidence when there's an actionable, calibration-logged edge.
Alert-and-confirm only. No order placement, ever (see CLAUDE.md hard rules).

Architecture at a glance:

    [scheduler] -> poller (Kalshi prices) ----\
                -> ingester (threads->claims) --> store (SQLite)
                                                    |
                                              signal engine
                                       (edges, coherence, montecarlo)
                                                    |
                                          gate + dedupe + logging
                                                    |
                                             Telegram alert
                                                    |
                                     resolver (outcomes -> calibration)

Build phases in order. Do not start a phase until the previous one's
acceptance criteria pass as tests.

---

## Phase 0 — skeleton, storage, doctor

Create `app/` package: `store.py`, `config.py`, `log.py`, `doctor.py`,
`clock.py` (time helpers). Create `config.example.json`:

```json
{
  "show": {"tag": "bb27", "name": "Big Brother 27",
           "elimination_weekday": "Thu", "elimination_hour_utc": 1},
  "markets": [
    {"kind": "elim_next", "event_ticker": "FILL-FROM-KALSHI"},
    {"kind": "winner",    "event_ticker": "FILL-FROM-KALSHI"},
    {"kind": "final3",    "event_ticker": "FILL-FROM-KALSHI"}
  ],
  "threads": {"subreddit": "BigBrother",
              "title_patterns": ["Live Feed Updates", "Eviction Discussion"]},
  "model": {"T1_BASE": 0.92, "T1_MARGIN_BONUS": 0.01, "T1_CAP": 0.96,
            "T2_BASE": 0.78, "T2_CORROB_BONUS": 0.02, "T2_CAP": 0.88,
            "T3_BLOCK_SHARE": 0.85, "T4_SHRINK": 0.5,
            "FLOOR": 0.01, "CEIL": 0.97,
            "mc_drift": 0.0, "mc_jury": 0.0, "coherence_k": 1.0,
            "constants_version": "v1"},
  "signals": {"edge_threshold": 0.08, "realert_delta": 0.05,
              "min_evidence_tier": "T2"},
  "cadence": {"poll_minutes": 20, "ingest_per_day": 2,
              "ingest_hot_minutes": 60, "hot_window_hours": 24}
}
```

SQLite schema (all tables get `id INTEGER PRIMARY KEY` and `created_at TEXT`):

- `players(name TEXT UNIQUE, active INTEGER, aliases TEXT)` — aliases is a
  JSON list; canonicalization checks aliases too (nicknames are rampant).
- `price_snapshots(market_kind TEXT, ticker TEXT, player TEXT,
  yes_prob REAL, ts TEXT)` — one row per player per poll.
- `threads(url TEXT UNIQUE, title TEXT, fetched_at TEXT, raw_path TEXT)` —
  raw JSON saved to `data/threads/` for reprocessing.
- `claims(thread_id INT, type TEXT, target TEXT, direction TEXT,
  count_against INT, count_for INT, nominees TEXT, quote TEXT, author TEXT,
  comment_ts REAL, credibility TEXT, method TEXT)`.
- `estimates(player TEXT, p_elim REAL, evidence_tier TEXT,
  claim_ids TEXT, constants_version TEXT, ts TEXT)`.
- `signals(market_kind TEXT, player TEXT, direction TEXT, my_p REAL,
  mkt_p REAL, edge REAL, evidence_tier TEXT, estimate_id INT, ts TEXT,
  alerted INTEGER DEFAULT 0)`.
- `predictions(pred_id TEXT UNIQUE, p REAL, mkt REAL, note TEXT,
  logged_at TEXT, outcome INTEGER, resolved_at TEXT)` — mirrors
  calibration.py's JSON; write a two-way import/export so the CLI still works.
- `alerts(signal_id INT, channel TEXT, sent_at TEXT, message TEXT)`.

Acceptance criteria (tests):
- `python -m app.doctor` fails with clear messages on missing config/env, and
  passes on `config.example.json` + dummy env vars.
- Store round-trips every table; `predictions` exports to a JSON file that
  `core/calibration.py report` reads successfully.
- Fresh checkout -> README quickstart -> doctor green, in under 5 minutes.

## Phase 1 — Kalshi price poller

`app/poller.py`. Read Kalshi's CURRENT public docs first (hard rule 7):
endpoints, auth requirements for read-only market data, rate limits, and the
exact meaning of price fields (last vs bid/ask mid — prefer mid when both
sides exist; store what was used). Map markets -> players via the player
list + aliases; unknown tickers logged, not crashed.

[Resolved 2026-07, docs check] Kalshi's hierarchy is series -> event ->
markets: one EVENT per question (e.g. KXBIGBROTHERELIMINATION-26JUL16), one
yes/no MARKET per player under it. Config therefore names the event
(`event_ticker`, replacing the draft `ticker_pattern`); the poller calls
`GET /trade-api/v2/markets?event_ticker=...` (public, no auth; prices are
integer cents 1-99) and maps each returned market to a player via its
`yes_sub_title` / ticker suffix against the players table.

- Backoff: 429/5xx -> exponential, cap 15 min; network errors never kill the
  scheduler loop.
- Overround is NOT stripped at storage time (store raw); stripping happens in
  the signal engine so raw history stays honest.

Acceptance: with a mocked HTTP layer (fixture JSON responses), a poll cycle
writes correct `price_snapshots`; a 429 fixture triggers backoff; a malformed
response logs and skips. A `--once --dry-run` mode prints instead of writing.

## Phase 2 — ingestion service

`app/ingester.py`, wrapping `core/ingest.py` logic (import, don't fork):
find the freshest matching thread (subreddit search via public JSON), fetch,
extract (LLM if key present; heuristics otherwise — record `method`),
canonicalize names against `players` incl. aliases, run the estimate with
constants from config, store claims + estimate rows with claim-id links.

- Keep the block-consistency guard; store demoted claims too, flagged.
- Recency: if two T1 vote counts conflict, latest wins; log the conflict.
- Every estimate stores `constants_version`.

Acceptance: running against `tests/fixtures_sample_reddit.json` end-to-end
produces the same p_elim vector as the validated core pipeline (Fern ~0.93,
other nominee > off-block players, sarcastic off-block claim demoted with a
stored flag). No-API-key path works; fake-key path exercises the LLM branch
via a mocked HTTP layer.

## Phase 3 — signal engine

`app/signals.py`. On new data:
1. Latest estimate vs latest elim-market snapshot -> per-player edge
   (`my_p - mkt_p`, market overround-stripped). Emit signal if
   `abs(edge) >= edge_threshold` AND evidence tier >= `min_evidence_tier`.
2. Coherence hard-bound scan across elim/winner/final3 snapshots (violations
   are top-priority signals — label ARB-CHECK, they're rare and often stale
   quotes; the alert must say "verify both books are live").
3. Monte carlo (calibrated `mc_drift`/`mc_jury` from config) on the elim
   market -> winner/final3 BACK/FADE signals, band from config.
4. EVERY emitted signal writes a matching `predictions` row (the calibration
   gate) with an auto-generated pred_id: `{show}-{week}-{kind}-{player}`.
5. Dedupe: skip if an unalerted-or-alerted signal exists for the same
   (market_kind, player, direction) within the realert rules in CLAUDE.md.

Acceptance: synthetic store states produce exactly the expected signals
(edge above/below threshold, tier gating, dedupe suppression, re-alert on
0.05 move, ARB-CHECK on a hand-built bound violation). Every signal has a
predictions row; none duplicates.

## Phase 4 — scheduler + Telegram alerts

`app/scheduler.py` (a single long-running loop; cron-compatible `--once`
mode) and `app/notify.py` (Telegram sendMessage via stdlib urllib).

Alert format (keep it exactly this shape — it's designed for a 10-second
human sanity check):

    [edgewatch] BB27 wk5 ELIM — BACK Fern @ 61c
    my p: 0.93 (T1, feeds) | market: 0.61 | edge +0.32
    evidence: "Feeds confirm it, the vote is locked 5-1 against Fern..."
      — u/hamsterlover, 3h ago
    logged as bb27-wk5-elim-fern (paper). Season record: you 0.171 vs
    market 0.204 Brier over 23 resolved.
    NOT validated until 30+ resolved. Confirm manually before any trade.

Acceptance: mocked Telegram receives correctly formatted messages; alert
rows recorded; scheduler survives (logs and continues) a poller exception, an
ingester exception, and a notify failure; hot-window cadence kicks in within
24h of the configured elimination time.

## Phase 5 — resolver + weekly report

`app/resolver.py`: on/after elimination time, determine the outcome (from the
next thread's claims consensus and/or a results page listed in config), mark
the eliminated player inactive, resolve matching `predictions` rows, and DM a
weekly report: resolved calls, running You-vs-Market Brier, reliability
buckets, paper P&L (reuse `core/calibration.py` functions), and a reminder of
how many resolved predictions remain before the 30+ gate.

Acceptance: fixture "next week" thread resolves the prior week's predictions
correctly (including a NO outcome when the alert was wrong); ambiguous or
conflicting outcome evidence -> status NEEDS-CONFIRM DM instead of a guess;
weekly report numbers match `core/calibration.py report` on the exported
JSON to 4 decimals.

## Phase 6 (optional) — dashboard + recalibration

- Read-only single-page dashboard (Flask or FastAPI, one template): current
  field, latest estimates with quotes, open signals, calibration curves.
- `app/recalibrate.py`: at season end, export the season to
  `core/backtest.py` format, grid-search k/drift/jury and the T-constants on
  resolved data, propose (never auto-apply) a new `"model"` block with a diff
  and the log-loss deltas, bump `constants_version` on apply.

Acceptance: dashboard renders from a fixture DB; recalibrate produces a
proposed-config diff on synthetic season data and refuses to auto-apply.

---

## Non-goals (rejected on purpose)

- Auto-trading / order placement (hard rule 1).
- Multi-user, auth, cloud queues, containers-for-their-own-sake. One user,
  one process, one SQLite file.
- Scraping anything requiring login or defeating access controls.
- Real-time (<1 min) latency. These markets are thin; 20-min polling is fine.

## Reality checks to preserve in all user-facing surfaces

Edges are hypotheses until calibration proves them (30+ resolved, beating
market Brier). Thin books cap size even with real edge. Extraction can be
wrong — the quote is shown so the human can catch it. Season-over-season,
markets sharpen; expect edge decay and re-run recalibration each season.
