"""SQLite store for edgewatch. Single file data/edgewatch.db; schema from
SPEC.md Phase 0. ALL writes go through this module -- no raw SQL elsewhere.

Conventions enforced here:
  * every table has id INTEGER PRIMARY KEY and created_at TEXT (UTC ISO-8601)
  * list-valued columns (aliases, nominees, claim_ids) are stored as JSON text
    and decoded back to lists on read
  * probabilities are validated strictly inside (0, 1) -- rule 5, no 0s or 1s
  * predictions mirrors core/calibration.py's JSON records and round-trips to
    that format via export_predictions / import_predictions, so the core CLI
    keeps working on the same history
"""

import json
import sqlite3
from pathlib import Path

from app.clock import utc_now_iso

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = REPO_ROOT / "data" / "edgewatch.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS players (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    name TEXT UNIQUE NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    aliases TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS price_snapshots (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    market_kind TEXT NOT NULL,
    ticker TEXT NOT NULL,
    player TEXT NOT NULL,
    yes_prob REAL NOT NULL,
    ts TEXT NOT NULL,
    price_source TEXT
);
CREATE TABLE IF NOT EXISTS threads (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    url TEXT UNIQUE NOT NULL,
    title TEXT,
    fetched_at TEXT,
    raw_path TEXT
);
CREATE TABLE IF NOT EXISTS claims (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    thread_id INTEGER NOT NULL REFERENCES threads(id),
    type TEXT NOT NULL,
    target TEXT NOT NULL,
    direction TEXT,
    count_against INTEGER,
    count_for INTEGER,
    nominees TEXT,
    quote TEXT,
    author TEXT,
    comment_ts REAL,
    credibility TEXT,
    method TEXT,
    demoted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS estimates (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    player TEXT NOT NULL,
    p_elim REAL NOT NULL,
    evidence_tier TEXT,
    claim_ids TEXT NOT NULL DEFAULT '[]',
    constants_version TEXT NOT NULL,
    ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    market_kind TEXT NOT NULL,
    player TEXT NOT NULL,
    direction TEXT NOT NULL,
    my_p REAL NOT NULL,
    mkt_p REAL NOT NULL,
    edge REAL NOT NULL,
    evidence_tier TEXT,
    estimate_id INTEGER REFERENCES estimates(id),
    ts TEXT NOT NULL,
    alerted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS predictions (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    pred_id TEXT UNIQUE NOT NULL,
    p REAL NOT NULL,
    mkt REAL NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    logged_at TEXT NOT NULL,
    outcome INTEGER,
    resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    signal_id INTEGER NOT NULL REFERENCES signals(id),
    channel TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    message TEXT NOT NULL
);
"""

TABLES = ("players", "price_snapshots", "threads", "claims", "estimates",
          "signals", "predictions", "alerts")

# columns decoded from JSON text back to Python lists on read
_JSON_COLUMNS = {"aliases", "nominees", "claim_ids"}


class StoreError(Exception):
    pass


def _check_prob(name, value):
    if not (isinstance(value, (int, float)) and 0.0 < float(value) < 1.0):
        raise StoreError(f"{name} must be strictly between 0 and 1 (got {value!r}); "
                         "no probability is ever 0 or 1")
    return float(value)


class Store:
    """One connection to the edgewatch SQLite database. Usable as a context
    manager; commits per write so a crash never loses acknowledged rows."""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path and path != ":memory:" else path or DEFAULT_DB_PATH
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self):
        """Additive migrations for dbs created by earlier schema versions.
        price_source (Phase 1): records whether a snapshot's price came from
        the bid/ask mid or the last trade -- SPEC requires storing what was
        used."""
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(price_snapshots)")}
        if "price_source" not in cols:
            self.conn.execute("ALTER TABLE price_snapshots ADD COLUMN price_source TEXT")
        # demoted (Phase 2): block-consistency guard demotions are stored,
        # not discarded -- SPEC requires the flag.
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(claims)")}
        if "demoted" not in cols:
            self.conn.execute(
                "ALTER TABLE claims ADD COLUMN demoted INTEGER NOT NULL DEFAULT 0")

    # ---- lifecycle ----

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ---- generic helpers (internal + tests) ----

    def _insert(self, table: str, row: dict) -> int:
        row = {"created_at": utc_now_iso(), **row}
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        try:
            cur = self.conn.execute(
                f"INSERT INTO {table} ({cols}) VALUES ({marks})", list(row.values()))
        except sqlite3.IntegrityError as e:
            raise StoreError(f"insert into {table} failed: {e}") from e
        self.conn.commit()
        return cur.lastrowid

    def _decode(self, r: sqlite3.Row | None) -> dict | None:
        if r is None:
            return None
        d = dict(r)
        for col in _JSON_COLUMNS & d.keys():
            if d[col] is not None:
                d[col] = json.loads(d[col])
        return d

    def get(self, table: str, row_id: int) -> dict | None:
        if table not in TABLES:
            raise StoreError(f"unknown table {table!r}")
        r = self.conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone()
        return self._decode(r)

    def fetch_all(self, table: str) -> list[dict]:
        if table not in TABLES:
            raise StoreError(f"unknown table {table!r}")
        rows = self.conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
        return [self._decode(r) for r in rows]

    # ---- players ----

    def add_player(self, name: str, active: bool = True, aliases: list[str] | None = None) -> int:
        return self._insert("players", {
            "name": name, "active": int(active),
            "aliases": json.dumps(aliases or [])})

    def set_player_aliases(self, name: str, aliases: list[str]) -> None:
        """Replace a player's alias list (nicknames drift all season --
        Kalshi subtitles, feed-watcher shorthand, etc.)."""
        cur = self.conn.execute("UPDATE players SET aliases = ? WHERE name = ?",
                                (json.dumps(aliases), name))
        if cur.rowcount == 0:
            raise StoreError(f"no player named {name!r}")
        self.conn.commit()

    def set_player_active(self, name: str, active: bool) -> None:
        self.conn.execute("UPDATE players SET active = ? WHERE name = ?", (int(active), name))
        self.conn.commit()

    def canonical_player(self, name: str) -> str | None:
        """Resolve a name or nickname to the canonical player name, checking
        aliases too (nicknames are rampant in spoiler threads)."""
        needle = name.strip().lower()
        for p in self.fetch_all("players"):
            if p["name"].lower() == needle:
                return p["name"]
            if any(a.lower() == needle for a in p["aliases"]):
                return p["name"]
        return None

    # ---- price snapshots ----

    def add_price_snapshot(self, market_kind: str, ticker: str, player: str,
                           yes_prob: float, ts: str, price_source: str | None = None) -> int:
        return self._insert("price_snapshots", {
            "market_kind": market_kind, "ticker": ticker, "player": player,
            "yes_prob": _check_prob("yes_prob", yes_prob), "ts": ts,
            "price_source": price_source})

    # ---- threads ----

    def add_thread(self, url: str, title: str, fetched_at: str, raw_path: str) -> int:
        return self._insert("threads", {
            "url": url, "title": title, "fetched_at": fetched_at, "raw_path": raw_path})

    # ---- claims ----

    def add_claim(self, thread_id: int, type: str, target: str, direction: str | None = None,
                  count_against: int | None = None, count_for: int | None = None,
                  nominees: list[str] | None = None, quote: str | None = None,
                  author: str | None = None, comment_ts: float | None = None,
                  credibility: str | None = None, method: str | None = None) -> int:
        return self._insert("claims", {
            "thread_id": thread_id, "type": type, "target": target,
            "direction": direction, "count_against": count_against,
            "count_for": count_for,
            "nominees": json.dumps(nominees) if nominees is not None else None,
            "quote": quote, "author": author, "comment_ts": comment_ts,
            "credibility": credibility, "method": method})

    def set_claim_demoted(self, claim_id: int) -> None:
        """Flag a claim the block-consistency guard demoted (kept for
        traceability, excluded from the estimate that stored it)."""
        cur = self.conn.execute("UPDATE claims SET demoted = 1 WHERE id = ?", (claim_id,))
        if cur.rowcount == 0:
            raise StoreError(f"no claim with id {claim_id}")
        self.conn.commit()

    # ---- estimates ----

    def add_estimate(self, player: str, p_elim: float, evidence_tier: str,
                     claim_ids: list[int], constants_version: str, ts: str) -> int:
        return self._insert("estimates", {
            "player": player, "p_elim": _check_prob("p_elim", p_elim),
            "evidence_tier": evidence_tier, "claim_ids": json.dumps(claim_ids or []),
            "constants_version": constants_version, "ts": ts})

    # ---- signals ----

    def add_signal(self, market_kind: str, player: str, direction: str, my_p: float,
                   mkt_p: float, edge: float, evidence_tier: str | None,
                   estimate_id: int | None, ts: str) -> int:
        return self._insert("signals", {
            "market_kind": market_kind, "player": player, "direction": direction,
            "my_p": _check_prob("my_p", my_p), "mkt_p": _check_prob("mkt_p", mkt_p),
            "edge": edge, "evidence_tier": evidence_tier,
            "estimate_id": estimate_id, "ts": ts})

    def mark_signal_alerted(self, signal_id: int) -> None:
        self.conn.execute("UPDATE signals SET alerted = 1 WHERE id = ?", (signal_id,))
        self.conn.commit()

    # ---- alerts ----

    def add_alert(self, signal_id: int, channel: str, sent_at: str, message: str) -> int:
        return self._insert("alerts", {
            "signal_id": signal_id, "channel": channel,
            "sent_at": sent_at, "message": message})

    # ---- predictions (the calibration gate's ledger) ----

    def add_prediction(self, pred_id: str, p: float, mkt: float, note: str = "",
                       logged_at: str | None = None) -> int:
        return self._insert("predictions", {
            "pred_id": pred_id, "p": _check_prob("p", p), "mkt": _check_prob("mkt", mkt),
            "note": note or "", "logged_at": logged_at or utc_now_iso(),
            "outcome": None, "resolved_at": None})

    def resolve_prediction(self, pred_id: str, outcome: bool) -> None:
        row = self.conn.execute(
            "SELECT id, outcome FROM predictions WHERE pred_id = ?", (pred_id,)).fetchone()
        if row is None:
            raise StoreError(f"no prediction with pred_id {pred_id!r}")
        if row["outcome"] is not None:
            raise StoreError(f"prediction {pred_id!r} is already resolved")
        self.conn.execute(
            "UPDATE predictions SET outcome = ?, resolved_at = ? WHERE pred_id = ?",
            (int(outcome), utc_now_iso(), pred_id))
        self.conn.commit()

    # ---- two-way bridge to core/calibration.py's JSON format ----

    def export_predictions(self, path: str | Path) -> int:
        """Write all predictions as calibration.py's JSON list, so
        `CALIB_FILE=<path> python core/calibration.py report` works on the
        app's history. Returns the number of records written."""
        records = [{
            "id": r["pred_id"], "p": r["p"], "mkt": r["mkt"], "note": r["note"],
            "logged_at": r["logged_at"], "outcome": r["outcome"],
            "resolved_at": r["resolved_at"],
        } for r in self.fetch_all("predictions")]
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(records, f, indent=2)
        return len(records)

    def import_predictions(self, path: str | Path) -> int:
        """Merge a calibration.py JSON file into the predictions table.
        New pred_ids are inserted; existing unresolved rows pick up an
        outcome if the file has one; conflicting resolved rows are left
        alone. Returns the number of rows inserted or updated."""
        with open(path, encoding="utf-8") as f:
            records = json.load(f)
        if not isinstance(records, list):
            raise StoreError(f"{path} is not a calibration.py predictions file (expected a JSON list)")
        changed = 0
        for rec in records:
            pred_id = rec.get("id")
            if not pred_id:
                raise StoreError(f"prediction record missing 'id': {rec!r}")
            existing = self.conn.execute(
                "SELECT id, outcome FROM predictions WHERE pred_id = ?", (pred_id,)).fetchone()
            if existing is None:
                self._insert("predictions", {
                    "pred_id": pred_id, "p": _check_prob("p", rec["p"]),
                    "mkt": _check_prob("mkt", rec["mkt"]), "note": rec.get("note", "") or "",
                    "logged_at": rec.get("logged_at") or utc_now_iso(),
                    "outcome": rec.get("outcome"), "resolved_at": rec.get("resolved_at")})
                changed += 1
            elif existing["outcome"] is None and rec.get("outcome") is not None:
                self.conn.execute(
                    "UPDATE predictions SET outcome = ?, resolved_at = ? WHERE pred_id = ?",
                    (int(rec["outcome"]), rec.get("resolved_at") or utc_now_iso(), pred_id))
                self.conn.commit()
                changed += 1
        return changed
