"""Kalshi price poller (Phase 1).

API surface verified against Kalshi's current docs (docs.kalshi.com, 2026-07):

  base URL   https://api.elections.kalshi.com/trade-api/v2
  endpoint   GET /markets?event_ticker=...&status=open&limit=...&cursor=...
             -> {"markets": [...], "cursor": "..."}   empty cursor = last page
  auth       read-only market data is public, NO auth required
  rate       public reads allow ~10+ req/s on the basic tier; we make a
             handful of requests per 20-minute cycle, far below any limit,
             and back off exponentially on 429/5xx (cap 15 min) regardless
  prices     *_dollars strings on the market object (yes_bid_dollars,
             yes_ask_dollars, last_price_dollars, e.g. "0.3800") -- verified
             against live responses 2026-07-14. Legacy integer-cent fields
             (yes_bid: 38) are handled as a fallback for older payloads.

Hierarchy: series -> event -> markets. One EVENT per question (config's
event_ticker, e.g. KXBIGBROTHERELIMINATION-26JUL16); one yes/no MARKET per
player under it. Each market maps to a player via its yes_sub_title (usually
the player's name) or its ticker suffix, matched against the players table
including aliases. Unknown players are logged and skipped, never a crash.

Price rule (SPEC Phase 1): prefer the bid/ask mid when both sides exist,
else last_price; price_source on the snapshot records which was used.
Raw prices are stored -- overround stripping happens in the signal engine
(Phase 3), never at storage time, so raw history stays honest.

Usage (the long-running loop arrives with the Phase 4 scheduler):
  python -m app.poller --once            # one poll cycle, writes snapshots
  python -m app.poller --once --dry-run  # prints what it would write
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from app import config as config_mod
from app.clock import utc_now_iso
from app.log import log
from app.store import DEFAULT_DB_PATH, Store, StoreError

BASE_URL = "https://api.elections.kalshi.com/trade-api/v2"
USER_AGENT = "edgewatch/0.1 (personal research tool, low volume)"
PAGE_LIMIT = 100
MAX_ATTEMPTS = 6          # per request: first try + 5 backoff retries
BACKOFF_CAP_S = 900       # 15 minutes, per SPEC
REQUEST_SPACING_S = 0.5   # politeness gap between successive API requests


class PollError(Exception):
    """A request that still failed after backoff, or an unusable response."""


def backoff_delay(attempt: int) -> float:
    """Exponential backoff for attempt number n (0-based): 1, 2, 4, ... capped."""
    return float(min(2 ** attempt, BACKOFF_CAP_S))


def _default_fetch(url: str, timeout: float = 30.0) -> tuple[int, bytes]:
    """GET a URL, returning (status, body). HTTP errors return their status
    instead of raising so the retry logic can decide what to do."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class KalshiClient:
    """Thin read-only client. `fetch` and `sleep` are injectable so tests can
    run against fixture responses with no network and no real waiting."""

    def __init__(self, base_url: str = BASE_URL, fetch=_default_fetch, sleep=time.sleep):
        self.base_url = base_url.rstrip("/")
        self.fetch = fetch
        self.sleep = sleep

    def _request_json(self, path: str, params: dict) -> dict:
        url = f"{self.base_url}{path}?{urllib.parse.urlencode(params)}"
        last_status = None
        for attempt in range(MAX_ATTEMPTS):
            if attempt > 0:
                delay = backoff_delay(attempt - 1)
                log(f"poller: got {last_status} from {path}, backing off {delay:.0f}s "
                    f"(attempt {attempt + 1}/{MAX_ATTEMPTS})", "WARN")
                self.sleep(delay)
            try:
                status, body = self.fetch(url)
            except OSError as e:  # DNS failure, timeout, connection reset...
                last_status = f"network error: {e}"
                continue
            if status == 429 or 500 <= status < 600:
                last_status = status
                continue
            if status != 200:
                raise PollError(f"GET {path} returned HTTP {status}: {body[:200]!r}")
            try:
                return json.loads(body)
            except json.JSONDecodeError as e:
                raise PollError(f"GET {path} returned unparsable JSON: {e}") from e
        raise PollError(f"GET {path} still failing after {MAX_ATTEMPTS} attempts "
                        f"(last: {last_status})")

    def get_event_markets(self, event_ticker: str) -> list[dict]:
        """All markets under an event, following cursor pagination."""
        markets, cursor = [], ""
        while True:
            params = {"event_ticker": event_ticker, "limit": PAGE_LIMIT}
            if cursor:
                params["cursor"] = cursor
            data = self._request_json("/markets", params)
            page = data.get("markets")
            if not isinstance(page, list):
                raise PollError(f"response for event {event_ticker} has no 'markets' list "
                                f"(keys: {list(data)[:8]})")
            markets.extend(page)
            cursor = data.get("cursor") or ""
            if not cursor:
                return markets
            self.sleep(REQUEST_SPACING_S)


def extract_price(market: dict) -> tuple[float, str] | None:
    """Kalshi price -> probability, preferring the bid/ask mid (SPEC rule).

    Verified against live responses 2026-07-14: the current API quotes
    prices ONLY as *_dollars strings ("0.3800"); integer-cent fields
    (yes_bid: 38) appear in older docs/SDKs, so they're kept as a fallback.
    0 / "0.0000" is an empty side of the book, never a real price.
    Returns (yes_prob, price_source) or None if the market has no usable
    price (empty book and never traded)."""
    def prob(base):
        v = market.get(f"{base}_dollars")
        if v is not None:
            try:
                f = float(v)
            except (TypeError, ValueError):
                return None
            return f if 0.0 < f < 1.0 else None
        v = market.get(base)
        if isinstance(v, (int, float)) and 0 < v < 100:
            return v / 100.0
        return None

    bid, ask = prob("yes_bid"), prob("yes_ask")
    if bid is not None and ask is not None:
        return (bid + ask) / 2, "mid(yes_bid,yes_ask)"
    last = prob("last_price")
    if last is not None:
        return last, "last_price"
    return None


def map_player(store: Store, market: dict) -> str | None:
    """Market -> canonical player, via yes_sub_title / subtitle, then the
    ticker suffix (e.g. KXBIGBROTHER-26DEC31-DEE -> 'DEE'). None = unknown."""
    for key in ("yes_sub_title", "subtitle", "yes_subtitle", "title"):
        val = market.get(key)
        if val:
            hit = store.canonical_player(str(val))
            if hit:
                return hit
    ticker = str(market.get("ticker", ""))
    if "-" in ticker:
        return store.canonical_player(ticker.rsplit("-", 1)[-1])
    return None


def poll_once(cfg: dict, store: Store, client: KalshiClient, dry_run: bool = False) -> dict:
    """One poll cycle over every configured market. Per-event failures are
    logged and skipped so one bad market never kills the cycle (or, later,
    the scheduler loop). Returns a summary dict."""
    summary = {"written": 0, "skipped_unknown_player": 0, "skipped_no_price": 0,
               "events_failed": 0}
    for mkt_cfg in cfg["markets"]:
        kind, event_ticker = mkt_cfg["kind"], mkt_cfg["event_ticker"]
        if "FILL-FROM-KALSHI" in event_ticker:
            log(f"poller: {kind}: event_ticker not configured, skipping", "WARN")
            summary["events_failed"] += 1
            continue
        try:
            markets = client.get_event_markets(event_ticker)
        except PollError as e:
            log(f"poller: {kind} ({event_ticker}): {e}", "ERROR")
            summary["events_failed"] += 1
            continue

        ts = utc_now_iso()
        for m in markets:
            ticker = m.get("ticker", "?")
            priced = extract_price(m)
            if priced is None:
                log(f"poller: {ticker}: no usable price (empty book, no trades), skipped")
                summary["skipped_no_price"] += 1
                continue
            yes_prob, source = priced
            player = map_player(store, m)
            if player is None:
                log(f"poller: {ticker}: no player match "
                    f"(yes_sub_title={m.get('yes_sub_title')!r}), skipped", "WARN")
                summary["skipped_unknown_player"] += 1
                continue
            if dry_run:
                print(f"[dry-run] {kind:<10} {player:<18} yes={yes_prob:.2f} "
                      f"({source})  {ticker}")
            else:
                try:
                    store.add_price_snapshot(kind, ticker, player, yes_prob, ts,
                                             price_source=source)
                except StoreError as e:
                    log(f"poller: {ticker}: store rejected snapshot: {e}", "ERROR")
                    continue
            summary["written"] += 1
        self_desc = "dry-run, printed" if dry_run else "wrote"
        log(f"poller: {kind} ({event_ticker}): {self_desc} snapshots for "
            f"{summary['written']} market(s) so far this cycle")
    return summary


def main(argv=None, client: KalshiClient | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.poller",
                                 description="Kalshi price poller (one cycle)")
    ap.add_argument("--once", action="store_true",
                    help="run exactly one poll cycle (required until the Phase 4 scheduler)")
    ap.add_argument("--dry-run", action="store_true", help="print instead of writing")
    ap.add_argument("--config", help="config path (default: config.json)")
    ap.add_argument("--db", help="database path (default: data/edgewatch.db)")
    args = ap.parse_args(argv)

    if not args.once:
        ap.error("the long-running loop arrives with the Phase 4 scheduler; use --once")

    try:
        cfg = config_mod.load_config(args.config)
    except config_mod.ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    client = client or KalshiClient()
    with Store(args.db or DEFAULT_DB_PATH) as store:
        summary = poll_once(cfg, store, client, dry_run=args.dry_run)
    print(f"poll cycle done: {summary['written']} snapshot(s) "
          f"{'printed (dry-run)' if args.dry_run else 'written'}, "
          f"{summary['skipped_unknown_player']} unknown player(s), "
          f"{summary['skipped_no_price']} without prices, "
          f"{summary['events_failed']} event(s) failed")
    return 0 if summary["events_failed"] == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
