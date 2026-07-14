# CLAUDE.md — edgewatch

Prediction-market edge tracker for niche elimination-show markets (Kalshi-style).
It watches market prices, ingests public spoiler info, computes my probability
estimates, and ALERTS me when there's an actionable gap. It does not trade.

## What already exists (do not rewrite)

`core/` contains five validated, self-contained, dependency-free CLI tools.
They are the model layer. Treat them as a library with a stable interface:

- `core/calibration.py` — the honest gate. Logs predictions vs market price,
  resolves outcomes, reports Brier/log-loss "You vs Market" and paper P&L.
- `core/coherence.py` — cross-market checks: hard bound P(win) <= 1 - P(elim),
  plus a k-exponent model linking elimination odds to winner odds.
- `core/montecarlo.py` — season simulator deriving win/final-3 odds from the
  elimination market. Calibratable knobs: `--drift` (time-varying weakness),
  `--jury` (winner drawn from final N with prob j).
- `core/backtest.py` — replays past seasons, scores all models vs the market
  and a uniform floor, grid-searches k / drift / jury. Has a `synth` generator.
- `core/ingest.py` — fetch spoiler thread -> extract structured claims
  (Anthropic API if ANTHROPIC_API_KEY set, else regex heuristics) -> map
  claims to p_elim deterministically, with quoted provenance.

Refactor rule: you may IMPORT functions from these files or lift logic into
`app/` modules, but keep the CLIs working — they're the debugging surface.
If you change model behavior, a backtest run must justify it.

## Hard rules (never violate, even if asked casually)

1. **No auto-trading.** This app alerts; a human confirms and places any trade
   manually. Do not add order-placement code, even behind a flag.
2. **The calibration gate stays.** Every signal the app emits must also be
   logged to the calibration store with the market price at emit time. The
   dashboard/report must always surface the "You vs Market" Brier comparison.
   Never emit language implying validated edge before 30+ resolved predictions
   show the user beating the market.
3. **LLMs extract, code decides.** The Anthropic API turns thread text into
   structured claims with verbatim quotes. Probabilities are computed only by
   deterministic, inspectable code with named constants. Never let a model
   output a probability directly.
4. **Structural guards beat clever extraction.** Keep and extend the
   block-consistency guard in `ingest.py` (only nominees can be evicted absent
   a twist; off-block plan/vote claims get demoted with a printed warning).
5. **No probability is ever 0 or 1.** Floor 0.01, ceil 0.97, renormalize.
6. **Be polite to sources.** Reddit public .json endpoint: custom UA, low
   volume (max ~1 req/min, normal cadence far lower), exponential backoff on
   429/5xx. Never parallel-hammer.
7. **Verify external APIs against live docs.** Kalshi's API surface may have
   changed since the spec was written. Read their current docs before wiring
   endpoints; do not trust remembered paths or field names.

## Conventions

- Python 3.11+, stdlib-first. Allowed deps: none for `core/`; for `app/` keep
  it minimal (sqlite3, urllib are stdlib; a tiny web framework is OK in
  Phase 6 only).
- Storage: single SQLite file `data/edgewatch.db`. Schema in SPEC.md. All
  writes through `app/store.py`; no raw SQL scattered around.
- Config: `config.json` at repo root (gitignored; `config.example.json`
  committed). Secrets only via environment variables (ANTHROPIC_API_KEY,
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID). Never write secrets to disk or logs.
- Time: store UTC ISO-8601 everywhere; convert at display only.
- Every alert and every estimate row must be traceable: claim ids -> quote,
  author, thread url, extraction method, constants version.
- Logging: `app/log.py`, plain-text lines to `data/edgewatch.log`, no secrets.
- Tests: pytest-style but runnable with plain `python -m tests.run` (stdlib
  unittest is fine). Fixtures in `tests/`. Every phase's acceptance criteria
  in SPEC.md become tests before the phase is called done.

## Model constants live in one place

Move the tunable constants (T1_BASE etc. from ingest.py, drift/jury/k from
calibration runs) into `config.json` under `"model"`, with the code falling
back to the current defaults. Tag every stored estimate with the constants
snapshot used (`constants_version`), so recalibration doesn't corrupt history.

## Operational cadence (defaults, all configurable)

- Price poll: every 20 min while any tracked market is open.
- Thread ingest: 2x/day baseline; every 60 min in the final 24h before a
  scheduled elimination.
- Signal evaluation: after every poll or ingest that changed data.
- Alert dedupe: don't re-alert the same (market, direction) unless the edge
  moved by >= 0.05 or the evidence tier upgraded.
- Resolution check: hourly on elimination day until resolved.

## Definition of done, per phase

A phase is done when: acceptance criteria in SPEC.md pass as tests, the
README quickstart still works end-to-end on the fixtures, and `python -m
app.doctor` (build it in Phase 0) reports a healthy config/db/env.
