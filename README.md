# edgewatch

Alert-and-confirm edge tracker for niche elimination-show prediction markets.
Watches market prices, ingests public spoiler discussion, computes calibrated
probability estimates, and pings Telegram when there's an actionable gap —
with the quoted evidence attached. It never places trades.

## Layout

    core/     validated model tools (CLI, dependency-free) — the brain
    app/      the service (built per SPEC.md) — the plumbing
    tests/    fixtures + phase acceptance tests
    data/     sqlite db, saved threads, logs (gitignored)
    CLAUDE.md working rules for Claude Code
    SPEC.md   phased build plan, schemas, acceptance criteria

## Quickstart (core tools work today, before any app code)

    # try the season simulator on sample data
    python3 core/coherence.py sample > field.json
    python3 core/montecarlo.py run field.json

    # validate the whole model stack on synthetic seasons
    python3 core/backtest.py synth --seasons 12 > history.json
    python3 core/backtest.py run history.json --drift-grid 0 0.15 0.3 --jury-grid 0 0.3 0.6

    # run the ingestion pipeline on the test fixture
    python3 core/ingest.py fetch --from-file tests/fixtures_sample_reddit.json --out thread.json
    python3 core/ingest.py extract thread.json --out evidence.json --no-llm
    python3 core/ingest.py estimate evidence.json --players Ava,Ben,Cleo,Dax,Eli,Fern

## Quickstart (app, Phase 0)

    # config + env (dummy Telegram values are fine until Phase 4)
    cp config.example.json config.json
    export TELEGRAM_BOT_TOKEN=dummy TELEGRAM_CHAT_ID=dummy

    # health check: config, db schema, store round-trip, env
    python3 -m app.doctor

    # run the acceptance tests
    python3 -m tests.run

## First prompt for Claude Code

> Read CLAUDE.md and SPEC.md fully before writing anything. Then implement
> Phase 0 exactly as specified: the app/ skeleton, SQLite store, config
> loading, doctor command, and the acceptance tests for Phase 0. Run the
> tests and the README quickstart to prove nothing broke. Stop after Phase 0
> and summarize what you built and any spec ambiguities you found — do not
> start Phase 1 until I say so.

Then proceed one phase at a time. Before Phase 1, tell it to fetch and read
Kalshi's current API docs and summarize the relevant endpoints back to you
before writing the poller.

## Environment

    ANTHROPIC_API_KEY      LLM claim extraction (optional; heuristics otherwise)
    TELEGRAM_BOT_TOKEN     alerts (Phase 4+)
    TELEGRAM_CHAT_ID       alerts (Phase 4+)
    REDDIT_CLIENT_ID       live thread ingest (see below)
    REDDIT_CLIENT_SECRET   live thread ingest (see below)
    REDDIT_USERNAME        optional; appended to the User-Agent per reddit's rules

## Reddit access (one-time setup)

Reddit deprecated unauthenticated `.json` access in May 2026 — the public
endpoints return 403 no matter the User-Agent. The ingester therefore uses
reddit's free OAuth Data API (non-commercial tier, ~100 req/min; an ingest
run makes 3 requests). Setup, once:

1. Log in to reddit, open https://www.reddit.com/prefs/apps
2. "create another app…" -> type **script**, any name (e.g. `edgewatch`),
   redirect uri `http://localhost:8080` (unused but required)
3. The app's id appears under its name; the secret is labeled `secret`:

       export REDDIT_CLIENT_ID=<the id under the app name>
       export REDDIT_CLIENT_SECRET=<the secret>

`python3 -m app.ingester --dry-run` should then find and score the freshest
matching thread. Without credentials the ingester still works fully offline
via `--from-file`.

## The rule that makes this worth building

Every alert is also a logged paper prediction. Nothing is a "validated edge"
until 30+ resolved predictions show you beating the market's Brier score.
The app exists to make that discipline automatic, not to skip it.
