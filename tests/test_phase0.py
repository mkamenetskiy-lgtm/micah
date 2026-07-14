"""Phase 0 acceptance tests (SPEC.md):

  1. `python -m app.doctor` fails with clear messages on missing config/env,
     and passes on config.example.json + dummy env vars.
  2. The store round-trips every table; predictions export to a JSON file
     that `core/calibration.py report` reads successfully.
  3. (Fresh checkout -> README quickstart -> doctor green is exercised
     manually; the doctor subprocess tests here cover the automatable part.)
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app import config as config_mod
from app import log as log_mod
from app.clock import parse_iso, utc_now_iso
from app.store import Store, StoreError, TABLES

DUMMY_ENV = {"ANTHROPIC_API_KEY": "dummy-anthropic",
             "TELEGRAM_BOT_TOKEN": "dummy-token",
             "TELEGRAM_CHAT_ID": "dummy-chat"}


def run_doctor(extra_args=(), env_vars=None, unset=log_mod.SECRET_ENV_VARS):
    """Run `python -m app.doctor` as a real subprocess, with secret env vars
    stripped unless explicitly provided."""
    env = {k: v for k, v in os.environ.items() if k not in unset}
    env.update(env_vars or {})
    return subprocess.run(
        [sys.executable, "-m", "app.doctor", *extra_args],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=120)


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / "doctor.db")

    def test_missing_config_fails_with_clear_message(self):
        missing = str(Path(self.tmp.name) / "nope.json")
        r = run_doctor(["--config", missing, "--db", self.db], env_vars=DUMMY_ENV)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("config", r.stdout.lower())
        self.assertIn("config.example.json", r.stdout)  # tells the user the fix

    def test_invalid_config_json_fails(self):
        bad = Path(self.tmp.name) / "bad.json"
        bad.write_text("{this is not json")
        r = run_doctor(["--config", str(bad), "--db", self.db], env_vars=DUMMY_ENV)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not valid JSON", r.stdout)

    def test_missing_env_fails_with_clear_message(self):
        r = run_doctor(["--config", "config.example.json", "--db", self.db], env_vars={})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("TELEGRAM_BOT_TOKEN", r.stdout)
        self.assertIn("TELEGRAM_CHAT_ID", r.stdout)

    def test_example_config_and_dummy_env_passes(self):
        r = run_doctor(["--config", "config.example.json", "--db", self.db],
                       env_vars=DUMMY_ENV)
        self.assertEqual(r.returncode, 0, msg=r.stdout + r.stderr)
        self.assertIn("healthy", r.stdout)
        # the unfilled Kalshi tickers should surface as a warning, not a failure
        self.assertIn("FILL", r.stdout.upper())


class ConfigTests(unittest.TestCase):
    def test_example_config_loads_and_fills_defaults(self):
        cfg = config_mod.load_config(config_mod.EXAMPLE_CONFIG_PATH)
        self.assertEqual(cfg["model"]["T1_BASE"], 0.92)
        self.assertEqual(cfg["model"]["constants_version"], "v1")
        self.assertEqual(cfg["cadence"]["poll_minutes"], 20)

    def test_model_defaults_fill_omitted_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "config.json"
            cfg = json.loads(config_mod.EXAMPLE_CONFIG_PATH.read_text())
            cfg["model"] = {"constants_version": "v2-test"}  # everything else omitted
            p.write_text(json.dumps(cfg))
            loaded = config_mod.load_config(p)
            self.assertEqual(loaded["model"]["T2_BASE"], 0.78)   # fell back to default
            self.assertEqual(loaded["model"]["constants_version"], "v2-test")

    def test_missing_section_raises_config_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "config.json"
            cfg = json.loads(config_mod.EXAMPLE_CONFIG_PATH.read_text())
            del cfg["signals"]
            p.write_text(json.dumps(cfg))
            with self.assertRaises(config_mod.ConfigError) as ctx:
                config_mod.load_config(p)
            self.assertIn("signals", str(ctx.exception))

    def test_floor_ceil_rule_enforced(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "config.json"
            cfg = json.loads(config_mod.EXAMPLE_CONFIG_PATH.read_text())
            cfg["model"]["FLOOR"] = 0.0  # rule 5 violation: probabilities hit 0
            p.write_text(json.dumps(cfg))
            with self.assertRaises(config_mod.ConfigError):
                config_mod.load_config(p)


class StoreRoundTripTests(unittest.TestCase):
    """Acceptance: the store round-trips every table."""

    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.ts = utc_now_iso()

    def test_all_tables_covered_by_this_suite(self):
        covered = {"players", "price_snapshots", "threads", "claims",
                   "estimates", "signals", "predictions", "alerts"}
        self.assertEqual(covered, set(TABLES))

    def _assert_roundtrip(self, table, row_id, expected):
        row = self.store.get(table, row_id)
        self.assertIsNotNone(row)
        for key, value in expected.items():
            self.assertEqual(row[key], value, f"{table}.{key}")
        self.assertTrue(row["created_at"])
        parse_iso(row["created_at"])  # created_at is valid ISO-8601

    def test_players(self):
        rid = self.store.add_player("Fern", active=True, aliases=["Fernie", "F-dog"])
        self._assert_roundtrip("players", rid,
                               {"name": "Fern", "active": 1, "aliases": ["Fernie", "F-dog"]})
        self.assertEqual(self.store.canonical_player("f-DOG"), "Fern")
        self.assertIsNone(self.store.canonical_player("Nobody"))
        self.store.set_player_active("Fern", False)
        self.assertEqual(self.store.get("players", rid)["active"], 0)
        self.store.set_player_aliases("Fern", ["Fernie", "Fern B."])
        self.assertEqual(self.store.get("players", rid)["aliases"], ["Fernie", "Fern B."])
        self.assertEqual(self.store.canonical_player("fern b."), "Fern")
        with self.assertRaises(StoreError):
            self.store.set_player_aliases("Nobody", ["x"])
        with self.assertRaises(StoreError):
            self.store.add_player("Fern")  # UNIQUE(name)

    def test_price_snapshots(self):
        rid = self.store.add_price_snapshot("elim_next", "BB27-ELIM-FERN", "Fern", 0.61, self.ts)
        self._assert_roundtrip("price_snapshots", rid,
                               {"market_kind": "elim_next", "ticker": "BB27-ELIM-FERN",
                                "player": "Fern", "yes_prob": 0.61, "ts": self.ts})
        with self.assertRaises(StoreError):
            self.store.add_price_snapshot("elim_next", "T", "Fern", 1.0, self.ts)  # rule 5

    def test_threads_and_claims(self):
        tid = self.store.add_thread("https://reddit.com/r/BigBrother/x", "Week 4 feeds",
                                    self.ts, "data/threads/x.json")
        self._assert_roundtrip("threads", tid, {"url": "https://reddit.com/r/BigBrother/x",
                                                "title": "Week 4 feeds",
                                                "raw_path": "data/threads/x.json"})
        with self.assertRaises(StoreError):
            self.store.add_thread("https://reddit.com/r/BigBrother/x", "dup", self.ts, "p")

        cid = self.store.add_claim(
            tid, type="vote_count", target="Fern", direction="eliminated",
            count_against=5, count_for=1, nominees=["Fern", "Eli"],
            quote="the vote is locked 5-1 against Fern", author="hamsterlover",
            comment_ts=1752260000.0, credibility="feeds", method="heuristic")
        self._assert_roundtrip("claims", cid,
                               {"thread_id": tid, "type": "vote_count", "target": "Fern",
                                "count_against": 5, "count_for": 1,
                                "nominees": ["Fern", "Eli"], "credibility": "feeds",
                                "method": "heuristic"})
        with self.assertRaises(StoreError):
            self.store.add_claim(9999, type="plan", target="Eli")  # FK enforced

    def test_estimates_and_signals_and_alerts(self):
        tid = self.store.add_thread("https://r/t", "t", self.ts, "p")
        cid = self.store.add_claim(tid, type="vote_count", target="Fern")
        eid = self.store.add_estimate("Fern", 0.93, "T1", [cid], "v1", self.ts)
        self._assert_roundtrip("estimates", eid,
                               {"player": "Fern", "p_elim": 0.93, "evidence_tier": "T1",
                                "claim_ids": [cid], "constants_version": "v1", "ts": self.ts})

        sid = self.store.add_signal("elim_next", "Fern", "BACK", my_p=0.93, mkt_p=0.61,
                                    edge=0.32, evidence_tier="T1", estimate_id=eid, ts=self.ts)
        self._assert_roundtrip("signals", sid,
                               {"market_kind": "elim_next", "player": "Fern",
                                "direction": "BACK", "my_p": 0.93, "mkt_p": 0.61,
                                "edge": 0.32, "estimate_id": eid, "alerted": 0})
        self.store.mark_signal_alerted(sid)
        self.assertEqual(self.store.get("signals", sid)["alerted"], 1)

        aid = self.store.add_alert(sid, "telegram", self.ts, "[edgewatch] test")
        self._assert_roundtrip("alerts", aid,
                               {"signal_id": sid, "channel": "telegram",
                                "sent_at": self.ts, "message": "[edgewatch] test"})

    def test_predictions(self):
        rid = self.store.add_prediction("bb27-wk5-elim-fern", p=0.93, mkt=0.61,
                                        note="ingest heuristic")
        self._assert_roundtrip("predictions", rid,
                               {"pred_id": "bb27-wk5-elim-fern", "p": 0.93, "mkt": 0.61,
                                "note": "ingest heuristic", "outcome": None,
                                "resolved_at": None})
        self.store.resolve_prediction("bb27-wk5-elim-fern", True)
        row = self.store.get("predictions", rid)
        self.assertEqual(row["outcome"], 1)
        self.assertTrue(row["resolved_at"])
        with self.assertRaises(StoreError):
            self.store.resolve_prediction("bb27-wk5-elim-fern", False)  # already resolved
        with self.assertRaises(StoreError):
            self.store.resolve_prediction("no-such-id", True)
        with self.assertRaises(StoreError):
            self.store.add_prediction("bb27-wk5-elim-fern", p=0.5, mkt=0.5)  # UNIQUE
        with self.assertRaises(StoreError):
            self.store.add_prediction("bad-prob", p=0.0, mkt=0.5)  # rule 5

    def test_persistence_across_connections(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "e.db"
            with Store(db) as s1:
                s1.add_player("Ava", aliases=["The Queen"])
            with Store(db) as s2:
                self.assertEqual(s2.canonical_player("the queen"), "Ava")


class CalibrationBridgeTests(unittest.TestCase):
    """Acceptance: predictions export to a JSON file that
    `core/calibration.py report` reads successfully."""

    def test_export_feeds_calibration_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "predictions.json"
            with Store(":memory:") as s:
                s.add_prediction("bb27-wk4-elim-fern", p=0.93, mkt=0.61, note="T1 feeds")
                s.add_prediction("bb27-wk4-elim-eli", p=0.05, mkt=0.25)
                s.add_prediction("bb27-wk5-elim-dax", p=0.40, mkt=0.35)  # stays pending
                s.resolve_prediction("bb27-wk4-elim-fern", True)
                s.resolve_prediction("bb27-wk4-elim-eli", False)
                n = s.export_predictions(out)
            self.assertEqual(n, 3)

            env = dict(os.environ, CALIB_FILE=str(out))
            r = subprocess.run(
                [sys.executable, str(REPO_ROOT / "core" / "calibration.py"), "report"],
                env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, msg=r.stdout + r.stderr)
            self.assertIn("CALIBRATION REPORT (2 resolved predictions)", r.stdout)
            self.assertIn("You vs Market", r.stdout)

            r = subprocess.run(
                [sys.executable, str(REPO_ROOT / "core" / "calibration.py"), "list"],
                env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0)
            self.assertIn("bb27-wk5-elim-dax", r.stdout)
            self.assertIn("PENDING", r.stdout)

    def test_import_round_trips_calibration_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "predictions.json"
            with Store(":memory:") as s:
                s.add_prediction("a", p=0.7, mkt=0.6)
                s.add_prediction("b", p=0.2, mkt=0.3)
                s.resolve_prediction("a", True)
                s.export_predictions(out)
            with Store(":memory:") as s2:
                self.assertEqual(s2.import_predictions(out), 2)
                rows = {r["pred_id"]: r for r in s2.fetch_all("predictions")}
                self.assertEqual(rows["a"]["outcome"], 1)
                self.assertIsNone(rows["b"]["outcome"])
                # re-import is a no-op, not a duplicate or a crash
                self.assertEqual(s2.import_predictions(out), 0)

    def test_import_picks_up_cli_resolutions(self):
        """A user can resolve via the core CLI and merge the result back."""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "predictions.json"
            with Store(Path(tmp) / "e.db") as s:
                s.add_prediction("bb27-wk4-elim-fern", p=0.93, mkt=0.61)
                s.export_predictions(out)
                env = dict(os.environ, CALIB_FILE=str(out))
                r = subprocess.run(
                    [sys.executable, str(REPO_ROOT / "core" / "calibration.py"),
                     "resolve", "--id", "bb27-wk4-elim-fern", "--outcome", "yes"],
                    env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 0, msg=r.stdout + r.stderr)
                self.assertEqual(s.import_predictions(out), 1)
                row = s.fetch_all("predictions")[0]
                self.assertEqual(row["outcome"], 1)


class LogTests(unittest.TestCase):
    def test_log_writes_line_and_scrubs_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "edgewatch.log"
            secret = "sk-ant-supersecret-123"
            old = os.environ.get("ANTHROPIC_API_KEY")
            os.environ["ANTHROPIC_API_KEY"] = secret
            try:
                log_mod.log(f"calling api with key {secret}", "WARN", path=path)
            finally:
                if old is None:
                    del os.environ["ANTHROPIC_API_KEY"]
                else:
                    os.environ["ANTHROPIC_API_KEY"] = old
            content = path.read_text()
            self.assertNotIn(secret, content)
            self.assertIn("***ANTHROPIC_API_KEY***", content)
            self.assertIn("WARN", content)
            with self.assertRaises(ValueError):
                log_mod.log("x", level="NOTALEVEL", path=path)


class ClockTests(unittest.TestCase):
    def test_utc_iso_round_trip(self):
        ts = utc_now_iso()
        dt = parse_iso(ts)
        self.assertIsNotNone(dt.tzinfo)
        self.assertEqual(dt.utcoffset().total_seconds(), 0)


if __name__ == "__main__":
    unittest.main()
