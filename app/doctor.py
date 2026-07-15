"""Health check: `python -m app.doctor`. Verifies config, database, layout,
and environment, printing one line per check. Exits 0 only when nothing
FAILed; warnings are informational. Every phase's definition of done includes
this reporting healthy.

Env policy (Phase 0):
  * ANTHROPIC_API_KEY  optional -- ingest falls back to heuristics (warn)
  * TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID  required -- alerts are the product;
    dummy values are fine until Phase 4 wires real alerting
  * REDDIT_CLIENT_ID, REDDIT_CLIENT_SECRET  optional but needed for live
    thread ingest (warn) -- reddit deprecated unauthenticated .json access,
    so the ingester uses the free OAuth Data API when these are set
"""

import argparse
import os
import sys

from app import config as config_mod
from app import log as log_mod
from app.store import DEFAULT_DB_PATH, Store, TABLES

OK, WARN, FAIL = "ok", "warn", "FAIL"

CORE_TOOLS = ("calibration.py", "coherence.py", "montecarlo.py", "backtest.py", "ingest.py")


class Report:
    def __init__(self):
        self.lines = []
        self.failures = 0
        self.warnings = 0

    def add(self, status, name, detail):
        if status == FAIL:
            self.failures += 1
        elif status == WARN:
            self.warnings += 1
        self.lines.append(f"  {status:<5} {name:<8} {detail}")


def check_python(rep):
    if sys.version_info < (3, 11):
        rep.add(FAIL, "python", f"{sys.version.split()[0]} found; edgewatch needs 3.11+")
    else:
        rep.add(OK, "python", sys.version.split()[0])


def check_layout(rep):
    missing = [t for t in CORE_TOOLS if not (config_mod.REPO_ROOT / "core" / t).exists()]
    if missing:
        rep.add(FAIL, "layout", f"core/ tools missing: {', '.join(missing)}")
    else:
        rep.add(OK, "layout", f"core/ has all {len(CORE_TOOLS)} model tools")
    fixture = config_mod.REPO_ROOT / "tests" / "fixtures_sample_reddit.json"
    if not fixture.exists():
        rep.add(WARN, "layout", "tests/fixtures_sample_reddit.json missing (ingest tests need it)")


def check_config(rep, config_path):
    try:
        cfg = config_mod.load_config(config_path)
    except config_mod.ConfigError as e:
        rep.add(FAIL, "config", str(e))
        return None
    rep.add(OK, "config",
            f"loaded ({cfg['show']['tag']}, constants {cfg['model']['constants_version']})")
    unfilled = [m["kind"] for m in cfg["markets"] if "FILL-FROM-KALSHI" in str(m["event_ticker"])]
    if unfilled:
        rep.add(WARN, "config",
                f"event_ticker not filled in for: {', '.join(unfilled)} (needed by the poller)")
    return cfg


def check_db(rep, db_path):
    try:
        with Store(db_path) as store:
            have = {r["name"] for r in store.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            missing = [t for t in TABLES if t not in have]
            if missing:
                rep.add(FAIL, "db", f"{db_path}: missing tables {', '.join(missing)}")
                return
            integrity = store.conn.execute("PRAGMA quick_check").fetchone()[0]
            if integrity != "ok":
                rep.add(FAIL, "db", f"{db_path}: integrity check said {integrity!r}")
                return
            counts = {t: store.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                      for t in TABLES}
        rep.add(OK, "db", f"{db_path}: all {len(TABLES)} tables present "
                          f"({sum(counts.values())} rows total)")
    except Exception as e:
        rep.add(FAIL, "db", f"cannot open/init {db_path}: {e}")


def check_store_roundtrip(rep):
    """Exercise the write path against a throwaway in-memory db so the real
    db is never polluted with doctor junk."""
    try:
        with Store(":memory:") as s:
            s.add_player("DoctorCheck", aliases=["dc"])
            pid = s.add_prediction("doctor-check", p=0.5, mkt=0.5, note="self-test")
            s.resolve_prediction("doctor-check", True)
            row = s.get("predictions", pid)
            assert row["outcome"] == 1 and s.canonical_player("dc") == "DoctorCheck"
        rep.add(OK, "store", "in-memory write/read round-trip passed")
    except Exception as e:
        rep.add(FAIL, "store", f"round-trip failed: {e}")


def check_env(rep):
    if os.environ.get("ANTHROPIC_API_KEY"):
        rep.add(OK, "env", "ANTHROPIC_API_KEY set (LLM extraction available)")
    else:
        rep.add(WARN, "env", "ANTHROPIC_API_KEY not set -- ingest will use cruder "
                             "heuristic extraction")
    for var in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        if os.environ.get(var):
            rep.add(OK, "env", f"{var} set")
        else:
            rep.add(FAIL, "env", f"{var} not set -- required for alerts; export a "
                                 f"dummy value until Phase 4 wires real Telegram alerts")
    if os.environ.get("REDDIT_CLIENT_ID") and os.environ.get("REDDIT_CLIENT_SECRET"):
        rep.add(OK, "env", "REDDIT_CLIENT_ID/SECRET set (OAuth thread ingest available)")
    else:
        rep.add(WARN, "env", "REDDIT_CLIENT_ID/REDDIT_CLIENT_SECRET not set -- live "
                             "thread ingest will fail (reddit requires OAuth now); "
                             "create a free script app at reddit.com/prefs/apps")


def run(config_path=None, db_path=None, quiet=False) -> int:
    rep = Report()
    check_python(rep)
    check_layout(rep)
    check_config(rep, config_path)
    check_db(rep, db_path or DEFAULT_DB_PATH)
    check_store_roundtrip(rep)
    check_env(rep)

    out = ["edgewatch doctor"] + rep.lines
    if rep.failures:
        out.append(f"\nUNHEALTHY: {rep.failures} problem(s), {rep.warnings} warning(s). "
                   "Fix the FAIL lines above.")
    else:
        out.append(f"\nhealthy ({rep.warnings} warning(s))")
    text = "\n".join(out)
    if not quiet:
        print(text)
    try:
        log_mod.log(f"doctor: {'UNHEALTHY' if rep.failures else 'healthy'} "
                    f"({rep.failures} fail, {rep.warnings} warn)")
    except OSError:
        pass  # a read-only checkout shouldn't mask the report itself
    return 1 if rep.failures else 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m app.doctor",
                                 description="edgewatch health check")
    ap.add_argument("--config", help="config path (default: config.json at repo root)")
    ap.add_argument("--db", help="database path (default: data/edgewatch.db)")
    args = ap.parse_args(argv)
    return run(config_path=args.config, db_path=args.db)


if __name__ == "__main__":
    sys.exit(main())
