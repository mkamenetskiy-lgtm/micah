"""Phase 1 acceptance tests (SPEC.md):

  - with a mocked HTTP layer (fixture JSON responses), a poll cycle writes
    correct price_snapshots
  - a 429 fixture triggers backoff
  - a malformed response logs and skips
  - a --once --dry-run mode prints instead of writing

Plus: unknown players are logged and skipped (not crashed), pagination is
followed, backoff is capped at 15 minutes, and repeated failures give up
cleanly instead of raising out of the poll cycle.
"""

import io
import json
import tempfile
import unittest
import urllib.parse
from contextlib import redirect_stdout
from pathlib import Path

from app import poller
from app.log import DEFAULT_LOG_PATH
from app.poller import KalshiClient, PollError, backoff_delay, extract_price, poll_once
from app.store import Store

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE = json.loads((REPO_ROOT / "tests" / "fixtures_kalshi_markets.json").read_text())

EVENT = "KXBIGBROTHERELIMINATION-26JUL16"
CFG = {"markets": [{"kind": "elim_next", "event_ticker": EVENT}]}


def fixture_fetch(url, timeout=30.0):
    """Serve the two fixture pages keyed on the cursor query param."""
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    page = "page2" if q.get("cursor") == ["CURSOR-PAGE-2"] else "page1"
    return 200, json.dumps(FIXTURE[page]).encode()


def seeded_store(db_path=":memory:"):
    s = Store(db_path)
    s.add_player("Mallory Aurichio", aliases=["Mallory"])
    s.add_player("Taylor Brown", aliases=["Taylor"])
    s.add_player("Dee Valladares", aliases=["Dee"])
    s.add_player("Chuck Anyanwu", aliases=["Chuck"])
    return s


def log_tail(n=40):
    if not DEFAULT_LOG_PATH.exists():
        return ""
    return "\n".join(DEFAULT_LOG_PATH.read_text().splitlines()[-n:])


class ScriptedFetch:
    """Return a scripted sequence of (status, body) responses."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def __call__(self, url, timeout=30.0):
        self.calls += 1
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]


class PollCycleTests(unittest.TestCase):
    def test_poll_cycle_writes_correct_snapshots(self):
        sleeps = []
        client = KalshiClient(fetch=fixture_fetch, sleep=sleeps.append)
        store = seeded_store()
        self.addCleanup(store.close)

        summary = poll_once(CFG, store, client)

        rows = {r["player"]: r for r in store.fetch_all("price_snapshots")}
        # Mallory: both sides quoted 61/63 -> mid 0.62
        self.assertAlmostEqual(rows["Mallory Aurichio"]["yes_prob"], 0.62)
        self.assertEqual(rows["Mallory Aurichio"]["price_source"], "mid(yes_bid,yes_ask)")
        self.assertEqual(rows["Mallory Aurichio"]["market_kind"], "elim_next")
        self.assertEqual(rows["Mallory Aurichio"]["ticker"], f"{EVENT}-MAL")
        # Taylor: empty book, falls back to last_price 25c
        self.assertAlmostEqual(rows["Taylor Brown"]["yes_prob"], 0.25)
        self.assertEqual(rows["Taylor Brown"]["price_source"], "last_price")
        # Dee arrives on page 2 -> pagination followed
        self.assertAlmostEqual(rows["Dee Valladares"]["yes_prob"], 0.04)
        # Chuck: no book, never traded -> skipped, and Zingbot -> unknown player
        self.assertNotIn("Chuck Anyanwu", rows)
        self.assertEqual(summary["written"], 3)
        self.assertEqual(summary["skipped_no_price"], 1)
        self.assertEqual(summary["skipped_unknown_player"], 1)
        self.assertEqual(summary["events_failed"], 0)
        self.assertIn("no player match", log_tail())

    def test_ticker_suffix_fallback_maps_player(self):
        # no usable subtitle -> the ticker suffix must still resolve via alias
        market = {"ticker": f"{EVENT}-DEE", "yes_sub_title": ""}
        store = seeded_store()
        self.addCleanup(store.close)
        self.assertEqual(poller.map_player(store, market), "Dee Valladares")

    def test_extract_price_from_live_dollars_format(self):
        # exact price fields from a live response captured 2026-07-14
        taylor = {"yes_bid_dollars": "0.0800", "yes_ask_dollars": "0.1000",
                  "last_price_dollars": "0.1000", "no_bid_dollars": "0.9000"}
        prob, source = extract_price(taylor)
        self.assertAlmostEqual(prob, 0.09)
        self.assertEqual(source, "mid(yes_bid,yes_ask)")
        ashley = {"yes_bid_dollars": "0.3700", "yes_ask_dollars": "0.3800",
                  "last_price_dollars": "0.3800"}
        prob, source = extract_price(ashley)
        self.assertAlmostEqual(prob, 0.375)
        # empty book in dollars format -> last trade
        self.assertEqual(extract_price({"yes_bid_dollars": "0.0000",
                                        "yes_ask_dollars": "0.0000",
                                        "last_price_dollars": "0.2500"}),
                         (0.25, "last_price"))
        # unparsable dollars strings are not prices
        self.assertIsNone(extract_price({"yes_bid_dollars": "n/a",
                                         "yes_ask_dollars": "",
                                         "last_price_dollars": None}))

    def test_extract_price_rejects_unusable_books(self):
        self.assertIsNone(extract_price({"yes_bid_dollars": "0.0000",
                                         "yes_ask_dollars": "0.0000",
                                         "last_price_dollars": "0.0000"}))
        self.assertIsNone(extract_price({}))
        # legacy integer-cent payloads still work as a fallback
        self.assertEqual(extract_price({"yes_bid": 0, "yes_ask": 40, "last_price": 38}),
                         (0.38, "last_price"))
        self.assertEqual(extract_price({"yes_bid": 61, "yes_ask": 63, "last_price": 60}),
                         (0.62, "mid(yes_bid,yes_ask)"))


class BackoffTests(unittest.TestCase):
    def test_429_triggers_exponential_backoff_then_succeeds(self):
        ok = json.dumps({"markets": [], "cursor": ""}).encode()
        fetch = ScriptedFetch([(429, b"too many"), (429, b"too many"), (200, ok)])
        sleeps = []
        client = KalshiClient(fetch=fetch, sleep=sleeps.append)
        markets = client.get_event_markets(EVENT)
        self.assertEqual(markets, [])
        self.assertEqual(fetch.calls, 3)
        self.assertEqual(sleeps, [1.0, 2.0])  # exponential: 1s then 2s
        self.assertIn("backing off", log_tail())

    def test_backoff_caps_at_15_minutes(self):
        self.assertEqual(backoff_delay(0), 1.0)
        self.assertEqual(backoff_delay(4), 16.0)
        self.assertEqual(backoff_delay(30), 900.0)  # capped, never more

    def test_persistent_5xx_gives_up_without_killing_the_cycle(self):
        fetch = ScriptedFetch([(503, b"nope")])
        sleeps = []
        client = KalshiClient(fetch=fetch, sleep=sleeps.append)
        store = seeded_store()
        self.addCleanup(store.close)
        summary = poll_once(CFG, store, client)  # must not raise
        self.assertEqual(summary["events_failed"], 1)
        self.assertEqual(summary["written"], 0)
        self.assertEqual(fetch.calls, poller.MAX_ATTEMPTS)
        self.assertEqual(len(sleeps), poller.MAX_ATTEMPTS - 1)
        self.assertIn("still failing", log_tail())

    def test_network_errors_are_retried_not_fatal(self):
        ok = json.dumps({"markets": [], "cursor": ""}).encode()
        calls = {"n": 0}

        def flaky(url, timeout=30.0):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("connection reset")
            return 200, ok

        client = KalshiClient(fetch=flaky, sleep=lambda s: None)
        self.assertEqual(client.get_event_markets(EVENT), [])
        self.assertEqual(calls["n"], 2)


class MalformedResponseTests(unittest.TestCase):
    def test_unparsable_json_logs_and_skips(self):
        client = KalshiClient(fetch=ScriptedFetch([(200, b"<html>maintenance</html>")]),
                              sleep=lambda s: None)
        store = seeded_store()
        self.addCleanup(store.close)
        summary = poll_once(CFG, store, client)  # must not raise
        self.assertEqual(summary["events_failed"], 1)
        self.assertEqual(store.fetch_all("price_snapshots"), [])
        self.assertIn("unparsable JSON", log_tail())

    def test_missing_markets_key_logs_and_skips(self):
        body = json.dumps({"error": "unknown event"}).encode()
        client = KalshiClient(fetch=ScriptedFetch([(200, body)]), sleep=lambda s: None)
        store = seeded_store()
        self.addCleanup(store.close)
        summary = poll_once(CFG, store, client)
        self.assertEqual(summary["events_failed"], 1)
        self.assertIn("no 'markets' list", log_tail())

    def test_unexpected_4xx_is_an_event_failure_not_a_crash(self):
        client = KalshiClient(fetch=ScriptedFetch([(404, b"not found")]),
                              sleep=lambda s: None)
        store = seeded_store()
        self.addCleanup(store.close)
        summary = poll_once(CFG, store, client)
        self.assertEqual(summary["events_failed"], 1)


class DryRunTests(unittest.TestCase):
    def test_dry_run_prints_instead_of_writing(self):
        client = KalshiClient(fetch=fixture_fetch, sleep=lambda s: None)
        store = seeded_store()
        self.addCleanup(store.close)
        out = io.StringIO()
        with redirect_stdout(out):
            summary = poll_once(CFG, store, client, dry_run=True)
        printed = out.getvalue()
        self.assertEqual(store.fetch_all("price_snapshots"), [])  # wrote nothing
        self.assertEqual(summary["written"], 3)
        self.assertIn("[dry-run]", printed)
        self.assertIn("Mallory Aurichio", printed)
        self.assertIn("yes=0.62", printed)

    def test_cli_once_dry_run_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = json.loads((REPO_ROOT / "config.example.json").read_text())
            cfg["markets"] = CFG["markets"]
            cfg_path.write_text(json.dumps(cfg))
            db_path = Path(tmp) / "e.db"
            with Store(db_path) as s:
                s.add_player("Mallory Aurichio", aliases=["Mallory"])
                s.add_player("Taylor Brown", aliases=["Taylor"])
                s.add_player("Dee Valladares", aliases=["Dee"])

            client = KalshiClient(fetch=fixture_fetch, sleep=lambda s: None)
            out = io.StringIO()
            with redirect_stdout(out):
                rc = poller.main(["--once", "--dry-run", "--config", str(cfg_path),
                                  "--db", str(db_path)], client=client)
            self.assertEqual(rc, 0)
            self.assertIn("[dry-run]", out.getvalue())
            self.assertIn("printed (dry-run)", out.getvalue())
            with Store(db_path) as s:
                self.assertEqual(s.fetch_all("price_snapshots"), [])

    def test_cli_requires_once_until_scheduler_exists(self):
        with self.assertRaises(SystemExit):
            poller.main(["--dry-run"])


if __name__ == "__main__":
    unittest.main()
