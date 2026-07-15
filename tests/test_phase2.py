"""Phase 2 acceptance tests (SPEC.md):

  - running against tests/fixtures_sample_reddit.json end-to-end produces the
    same p_elim vector as the validated core pipeline (Fern ~0.93, other
    nominee > off-block players, sarcastic off-block claim demoted with a
    stored flag)
  - the no-API-key path works
  - the fake-key path exercises the LLM branch via a mocked HTTP layer

Plus: constants flow from config (not module globals), conflicting vote
counts resolve latest-wins with the conflict surfaced, dry-run writes
nothing, freshest-thread selection, and estimates carry constants_version.
"""

import base64
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from app import config as config_mod
from app import ingester
from app.ingester import (IngestError, RedditClient, estimate_from_claims,
                          find_freshest_thread, ingest_once)
from app.store import Store

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE = REPO_ROOT / "tests" / "fixtures_sample_reddit.json"
PLAYERS6 = ["Ava", "Ben", "Cleo", "Dax", "Eli", "Fern"]


def seeded_store():
    s = Store(":memory:")
    for name in PLAYERS6:
        s.add_player(name)
    return s


def example_cfg():
    return config_mod.load_config(config_mod.EXAMPLE_CONFIG_PATH)


def core_pipeline_p_elim():
    """Run the validated core CLI pipeline on the fixture and parse its
    p_elim table -- the reference the app pipeline must reproduce."""
    with tempfile.TemporaryDirectory() as tmp:
        t, e = Path(tmp) / "t.json", Path(tmp) / "e.json"
        for cmd in ([sys.executable, "core/ingest.py", "fetch",
                     "--from-file", str(FIXTURE), "--out", str(t)],
                    [sys.executable, "core/ingest.py", "extract", str(t),
                     "--out", str(e), "--no-llm"]):
            r = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, timeout=60)
            assert r.returncode == 0, r.stderr
        r = subprocess.run([sys.executable, "core/ingest.py", "estimate", str(e),
                            "--players", ",".join(PLAYERS6)],
                           cwd=REPO_ROOT, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        p = {}
        for line in r.stdout.splitlines():
            m = re.match(r"^\s+(\w+)\s+([\d.]+)%$", line)
            if m:
                p[m.group(1)] = float(m.group(2)) / 100.0
        assert len(p) == len(PLAYERS6), f"could not parse core output:\n{r.stdout}"
        return p


class EndToEndFixtureTests(unittest.TestCase):
    def run_ingest(self, store):
        # no-API-key path: empty key env + no_llm exercises pure heuristics
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
            return ingest_once(example_cfg(), store, from_file=str(FIXTURE), no_llm=True)

    def test_matches_validated_core_pipeline(self):
        with seeded_store() as store:
            summary = self.run_ingest(store)
            app_p = summary["result"]["p"]
        core_p = core_pipeline_p_elim()
        for player in PLAYERS6:
            # core prints rounded to 0.1%; anything within one rounding step matches
            self.assertAlmostEqual(app_p[player], core_p[player], delta=0.002,
                                   msg=f"{player}: app {app_p[player]:.4f} "
                                       f"vs core {core_p[player]:.4f}")

    def test_acceptance_shape_and_stored_rows(self):
        with seeded_store() as store:
            summary = self.run_ingest(store)
            p, tier = summary["result"]["p"], summary["result"]["tier"]

            # Fern ~0.93 on a T1 confirmed vote count
            self.assertGreater(p["Fern"], 0.90)
            self.assertLess(p["Fern"], 0.95)
            self.assertEqual(tier["Fern"], "T1")
            # other nominee beats every off-block player
            for off_block in ("Ava", "Ben", "Cleo", "Dax"):
                self.assertGreater(p["Eli"], p[off_block])
            self.assertEqual(tier["Eli"], "T3")

            # sarcastic off-block "Ben is going home" plan: stored AND flagged
            claims = store.fetch_all("claims")
            ben_plans = [c for c in claims if c["type"] == "plan" and c["target"] == "Ben"]
            self.assertEqual(len(ben_plans), 1)
            self.assertEqual(ben_plans[0]["demoted"], 1)
            self.assertIn("lmao", ben_plans[0]["quote"])  # the sarcastic comment
            # everything else is stored undemoted, method recorded
            self.assertTrue(all(c["method"] == "heuristic" for c in claims))
            self.assertTrue(all(c["demoted"] == 0 for c in claims if c["target"] != "Ben"))
            self.assertEqual(summary["method"], "heuristic")

            # thread row + raw copy for reprocessing
            threads = store.fetch_all("threads")
            self.assertEqual(len(threads), 1)
            self.assertTrue((REPO_ROOT / threads[0]["raw_path"]).exists())

            # one estimate per player, traceable
            estimates = store.fetch_all("estimates")
            self.assertEqual(len(estimates), len(PLAYERS6))
            by_player = {e["player"]: e for e in estimates}
            self.assertTrue(all(e["constants_version"] == "v1" for e in estimates))
            self.assertTrue(by_player["Fern"]["claim_ids"])  # links back to claims
            fern_claims = [store.get("claims", cid) for cid in by_player["Fern"]["claim_ids"]]
            self.assertTrue(any(c["type"] == "vote_count" for c in fern_claims))

    def test_dry_run_writes_nothing(self):
        with seeded_store() as store:
            with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
                summary = ingest_once(example_cfg(), store, from_file=str(FIXTURE),
                                      no_llm=True, dry_run=True)
            self.assertEqual(store.fetch_all("threads"), [])
            self.assertEqual(store.fetch_all("claims"), [])
            self.assertEqual(store.fetch_all("estimates"), [])
            self.assertGreater(summary["result"]["p"]["Fern"], 0.90)

    def test_requires_seeded_players(self):
        with Store(":memory:") as store:
            with self.assertRaises(IngestError):
                ingest_once(example_cfg(), store, from_file=str(FIXTURE), no_llm=True)


class FakeHTTPResponse:
    def __init__(self, body: bytes, status: int = 200):
        self.body, self.status = body, status

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


LLM_CLAIMS = [
    {"type": "nomination", "target": "Fern", "direction": "eliminated",
     "count_against": None, "count_for": None, "nominees": ["Fern", "Eli"],
     "quote": "Noms are Fern and Eli after the ceremony.",
     "author": "feedwatcher99", "ts": 1752200000, "credibility": "feeds"},
    {"type": "vote_count", "target": "Fern", "direction": "eliminated",
     "count_against": 5, "count_for": 1, "nominees": None,
     "quote": "the vote is locked 5-1 against Fern",
     "author": "hamsterlover", "ts": 1752260000, "credibility": "feeds"},
]


class LLMBranchTests(unittest.TestCase):
    def test_fake_key_exercises_llm_branch_via_mocked_http(self):
        api_response = {"content": [{"type": "text", "text": json.dumps(LLM_CLAIMS)}]}
        fake = FakeHTTPResponse(json.dumps(api_response).encode())
        with seeded_store() as store, \
                mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "fake-key-for-tests"}), \
                mock.patch("urllib.request.urlopen", return_value=fake) as m:
            summary = ingest_once(example_cfg(), store, from_file=str(FIXTURE))

            self.assertEqual(summary["method"], "llm")
            req = m.call_args[0][0]
            self.assertIn("api.anthropic.com", req.full_url)
            self.assertEqual(req.headers.get("X-api-key"), "fake-key-for-tests")

            claims = store.fetch_all("claims")
            self.assertEqual(len(claims), 2)
            self.assertTrue(all(c["method"] == "llm" for c in claims))
            self.assertGreater(summary["result"]["p"]["Fern"], 0.90)
            self.assertEqual(summary["result"]["tier"]["Fern"], "T1")

    def test_llm_failure_falls_back_to_heuristics(self):
        with seeded_store() as store, \
                mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "fake-key"}), \
                mock.patch("urllib.request.urlopen", side_effect=OSError("api down")):
            summary = ingest_once(example_cfg(), store, from_file=str(FIXTURE))
            self.assertEqual(summary["method"], "heuristic")
            self.assertGreater(summary["result"]["p"]["Fern"], 0.90)


class ModelBehaviorTests(unittest.TestCase):
    def nomination(self, nominees, ts=1):
        return {"type": "nomination", "target": nominees[0], "direction": "eliminated",
                "nominees": nominees, "author": "a", "ts": ts, "quote": "noms"}

    def vote(self, target, against, for_, ts, author="a"):
        return {"type": "vote_count", "target": target, "direction": "eliminated",
                "count_against": against, "count_for": for_, "author": author,
                "ts": ts, "credibility": "feeds", "quote": f"{against}-{for_} vs {target}"}

    def test_conflicting_vote_counts_latest_wins_and_conflict_surfaced(self):
        claims = [self.nomination(["Ava", "Ben"]),
                  self.vote("Ava", 5, 1, ts=100, author="early"),
                  self.vote("Ben", 4, 3, ts=200, author="late")]
        r = estimate_from_claims(claims, PLAYERS6)
        self.assertEqual(r["tier"]["Ben"], "T1")          # latest claim's target wins
        self.assertGreater(r["p"]["Ben"], r["p"]["Ava"])
        self.assertEqual(len(r["conflicts"]), 1)
        self.assertIn("latest wins: Ben 4-3", r["conflicts"][0])

    def test_constants_come_from_config_not_module_globals(self):
        claims = [self.nomination(["Ava", "Ben"]), self.vote("Ava", 5, 1, ts=100)]
        default = estimate_from_claims(claims, PLAYERS6)
        tweaked = estimate_from_claims(claims, PLAYERS6, {"T1_BASE": 0.50, "T1_CAP": 0.55})
        self.assertGreater(default["p"]["Ava"], 0.85)
        self.assertLess(tweaked["p"]["Ava"], 0.60)

    def test_block_guard_demotes_offblock_and_returns_them(self):
        claims = [self.nomination(["Ava", "Ben"]),
                  {"type": "plan", "target": "Cleo", "direction": "eliminated",
                   "author": "troll", "ts": 50, "quote": "Cleo is toast lol"}]
        r = estimate_from_claims(claims, PLAYERS6)
        self.assertEqual(len(r["demoted"]), 1)
        self.assertEqual(r["demoted"][0]["target"], "Cleo")
        # Cleo got no plan boost: she's off-block residual, below the nominees
        self.assertLess(r["p"]["Cleo"], r["p"]["Ava"])

    def test_probabilities_never_zero_or_one_and_sum_to_one(self):
        claims = [self.nomination(["Ava", "Ben"]), self.vote("Ava", 9, 0, ts=1)]
        r = estimate_from_claims(claims, PLAYERS6)
        self.assertAlmostEqual(sum(r["p"].values()), 1.0, places=9)
        for prob in r["p"].values():
            self.assertGreater(prob, 0.0)
            self.assertLess(prob, 1.0)


class RecordingFetch:
    """Fake HTTP layer: pops canned (status, body) responses and records
    every call's url/headers/data for assertions."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, timeout=30.0, headers=None, data=None):
        self.calls.append({"url": url, "headers": dict(headers or {}), "data": data})
        return self.responses.pop(0)


def public_client(fetch, sleep=lambda s: None):
    """A RedditClient pinned to unauthenticated mode (empty env), so tests
    don't flip behavior when the host has REDDIT_* vars set."""
    return RedditClient(fetch=fetch, sleep=sleep, env={})


LISTING = {"data": {"children": [
    {"kind": "t3", "data": {"title": "Weekly rant thread", "permalink": "/r/bb/1"}},
    {"kind": "t3", "data": {"title": "BB28 Week 1 - Live Feed Updates & Discussion",
                            "permalink": "/r/bb/2"}},
    {"kind": "t3", "data": {"title": "Old Live Feed Updates (wk0)", "permalink": "/r/bb/3"}},
]}}
LISTING_OK = (200, json.dumps(LISTING).encode())
TOKEN_OK = (200, json.dumps({"access_token": "tok-abc", "token_type": "bearer",
                             "expires_in": 3600}).encode())
CREDS_ENV = {"REDDIT_CLIENT_ID": "id123", "REDDIT_CLIENT_SECRET": "sec456"}


class FreshestThreadTests(unittest.TestCase):
    def test_picks_newest_matching_title(self):
        client = public_client(RecordingFetch([LISTING_OK]))
        found = find_freshest_thread(example_cfg(), client=client)
        self.assertEqual(found["url"], "https://www.reddit.com/r/bb/2")

    def test_returns_none_when_nothing_matches(self):
        empty = {"data": {"children": [
            {"kind": "t3", "data": {"title": "cat pictures", "permalink": "/r/bb/9"}}]}}
        client = public_client(RecordingFetch([(200, json.dumps(empty).encode())]))
        self.assertIsNone(find_freshest_thread(example_cfg(), client=client))

    def test_429_backs_off_then_succeeds(self):
        sleeps = []
        client = public_client(RecordingFetch([(429, b""), LISTING_OK]),
                               sleep=sleeps.append)
        found = find_freshest_thread(example_cfg(), client=client)
        self.assertIsNotNone(found)
        self.assertEqual(sleeps, [10])


class RedditAuthTests(unittest.TestCase):
    """Reddit deprecated unauthenticated .json access (May 2026); the client
    must use the free OAuth script-app flow when creds are set, and turn the
    public endpoint's 403 into an actionable setup message otherwise."""

    def oauth_client(self, fetch, sleep=lambda s: None):
        return RedditClient(fetch=fetch, sleep=sleep, env=dict(CREDS_ENV))

    def test_oauth_token_then_bearer_listing(self):
        fetch = RecordingFetch([TOKEN_OK, LISTING_OK])
        found = find_freshest_thread(example_cfg(), client=self.oauth_client(fetch))
        self.assertEqual(found["url"], "https://www.reddit.com/r/bb/2")

        token_call, listing_call = fetch.calls
        # token: POST to www.reddit.com with HTTP basic creds + client_credentials
        self.assertEqual(token_call["url"], ingester.TOKEN_URL)
        self.assertEqual(token_call["data"], b"grant_type=client_credentials")
        expected = "Basic " + base64.b64encode(b"id123:sec456").decode()
        self.assertEqual(token_call["headers"]["Authorization"], expected)
        # data: GET against oauth.reddit.com with the bearer token
        self.assertTrue(listing_call["url"].startswith(ingester.OAUTH_BASE + "/r/"))
        self.assertEqual(listing_call["headers"]["Authorization"], "bearer tok-abc")

    def test_expired_token_refreshed_once_mid_run(self):
        # app-only tokens last ~1h: a 401 must trigger exactly one re-auth
        fetch = RecordingFetch([TOKEN_OK, (401, b""), TOKEN_OK, LISTING_OK])
        found = find_freshest_thread(example_cfg(), client=self.oauth_client(fetch))
        self.assertIsNotNone(found)
        token_posts = [c for c in fetch.calls if c["url"] == ingester.TOKEN_URL]
        self.assertEqual(len(token_posts), 2)

    def test_bad_creds_raise_actionable_error(self):
        fetch = RecordingFetch([(401, b"")])
        with self.assertRaises(IngestError) as ctx:
            self.oauth_client(fetch).get_json("/r/bb/new.json?limit=50")
        self.assertIn("REDDIT_CLIENT_ID", str(ctx.exception))

    def test_public_403_raises_setup_instructions(self):
        # unauthenticated fallback hits reddit's deprecation 403: the error
        # must say how to fix it (script app + env vars), not just "403"
        fetch = RecordingFetch([(403, b"")])
        with self.assertRaises(IngestError) as ctx:
            public_client(fetch).get_json("/r/bb/new.json?limit=50")
        msg = str(ctx.exception)
        self.assertIn("REDDIT_CLIENT_ID", msg)
        self.assertIn("prefs/apps", msg)
        # and it went to old.reddit.com, not www (www 403s harder)
        self.assertTrue(fetch.calls[0]["url"].startswith(ingester.PUBLIC_BASE))

    def test_no_secrets_in_user_agent_or_urls(self):
        fetch = RecordingFetch([TOKEN_OK, LISTING_OK])
        find_freshest_thread(example_cfg(), client=self.oauth_client(fetch))
        for call in fetch.calls:
            self.assertNotIn("sec456", call["url"])
            self.assertNotIn("sec456", call["headers"].get("User-Agent", ""))


class CLITests(unittest.TestCase):
    def test_cli_from_file_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "e.db"
            with Store(db) as s:
                for name in PLAYERS6:
                    s.add_player(name)
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}), \
                    redirect_stdout(out):
                rc = ingester.main(["--from-file", str(FIXTURE), "--no-llm", "--dry-run",
                                    "--config", str(config_mod.EXAMPLE_CONFIG_PATH),
                                    "--db", str(db)])
            self.assertEqual(rc, 0)
            self.assertIn("Fern", out.getvalue())
            self.assertIn("UNCALIBRATED", out.getvalue())
            with Store(db) as s:
                self.assertEqual(s.fetch_all("estimates"), [])


if __name__ == "__main__":
    unittest.main()
