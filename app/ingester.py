"""Ingestion service (Phase 2): spoiler threads -> claims -> p_elim estimates.

Wraps core/ingest.py (imported, never forked): thread normalization and claim
extraction (LLM when ANTHROPIC_API_KEY is set, regex heuristics otherwise)
come straight from core. The deterministic claims -> p_elim model is LIFTED
from core/ingest.py cmd_estimate into estimate_from_claims(), parametrized by
the "model" constants in config.json instead of module globals -- with the
defaults it reproduces the core CLI's numbers exactly (the acceptance test
compares the two pipelines). Changing this model requires a backtest run
(CLAUDE.md refactor rule).

Division of labor is unchanged and non-negotiable: the LLM only EXTRACTS
structured claims with verbatim quotes; every probability comes from this
deterministic, inspectable code (hard rule 3).

The block-consistency guard is kept and extended (hard rule 4): off-block
plan/vote claims are demoted -- excluded from the estimate but STORED with a
demoted flag, so the paper trail shows what was ignored and why.

Traceability: every claim row carries quote/author/ts/method; every estimate
row carries claim_ids + constants_version + evidence tier.

Reddit access: reddit deprecated unauthenticated .json access in May 2026 —
the public endpoints now 403 regardless of User-Agent. The supported path for
low-volume personal use is the free OAuth Data API (non-commercial tier,
~100 requests/min): register a "script" app at https://www.reddit.com/prefs/apps
and export REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET (secrets stay in env, per
CLAUDE.md). RedditClient below uses the application-only client_credentials
flow (token from www.reddit.com/api/v1/access_token, bearer requests to
oauth.reddit.com, ~1h token lifetime, refreshed on 401). Without credentials
it falls back to the legacy public endpoint via old.reddit.com and turns a
403 into an actionable setup message.

Politeness (hard rule 6): at most three Reddit requests per run (token +
subreddit listing + one thread), descriptive UA per reddit's API rules,
exponential backoff on 429/5xx.

Usage:
  python -m app.ingester --from-file tests/fixtures_sample_reddit.json --no-llm
  python -m app.ingester                    # find freshest matching thread
  python -m app.ingester --dry-run          # print, write nothing
"""

import argparse
import base64
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from core import ingest as core_ingest

from app import config as config_mod
from app.clock import utc_now_iso
from app.log import log
from app.store import DEFAULT_DB_PATH, Store

REPO_ROOT = Path(__file__).resolve().parent.parent
THREADS_DIR = REPO_ROOT / "data" / "threads"
# reddit's API rules ask for a unique, descriptive UA: <platform>:<app>:<version>
USER_AGENT = "python:edgewatch:0.2 (personal research tool, low volume)"
MAX_ATTEMPTS = 3
BACKOFF_S = (10, 30)  # between attempts; we are a guest on a public endpoint

TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
OAUTH_BASE = "https://oauth.reddit.com"
PUBLIC_BASE = "https://old.reddit.com"

NO_CREDS_403_HINT = (
    "reddit returned HTTP 403: unauthenticated .json access was deprecated by "
    "reddit (May 2026) and no User-Agent fixes it. Use the free OAuth Data "
    "API instead: create a 'script' app at https://www.reddit.com/prefs/apps, "
    "then export REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET. The free "
    "non-commercial tier allows ~100 requests/min; an ingest run makes 3."
)

TIER_LABEL = {"T1": "confirmed vote count", "T2": "reported plan",
              "T3": "on the block", "T4": "sentiment/residual"}


class IngestError(Exception):
    pass


# ---------------------------------------------------------------------------
# Reddit fetching (OAuth Data API preferred, legacy public .json fallback)
# ---------------------------------------------------------------------------

def _default_fetch(url: str, timeout: float = 30.0, headers: dict | None = None,
                   data: bytes | None = None) -> tuple[int, bytes]:
    hdrs = {"User-Agent": USER_AGENT}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs, data=data)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _reddit_path(url: str) -> str:
    """Site-relative path (+query) of a reddit URL, so the client can route it
    to oauth.reddit.com or the public host as appropriate."""
    parts = urllib.parse.urlsplit(url)
    path = parts.path or "/"
    return path + (f"?{parts.query}" if parts.query else "")


class RedditClient:
    """Polite reddit access with two modes:

    * OAuth (preferred): REDDIT_CLIENT_ID + REDDIT_CLIENT_SECRET set ->
      application-only client_credentials token, bearer requests against
      oauth.reddit.com. App-only tokens last ~1h and have no refresh_token,
      so a 401 mid-run just fetches a fresh one (once).
    * Legacy public .json via old.reddit.com otherwise — deprecated by
      reddit; a 403 here raises an error explaining the OAuth setup.
    """

    def __init__(self, fetch=_default_fetch, sleep=time.sleep, env=None):
        env = os.environ if env is None else env
        self.fetch = fetch
        self.sleep = sleep
        self.client_id = (env.get("REDDIT_CLIENT_ID") or "").strip()
        self.client_secret = (env.get("REDDIT_CLIENT_SECRET") or "").strip()
        username = (env.get("REDDIT_USERNAME") or "").strip()
        self.user_agent = USER_AGENT + (f" (by /u/{username})" if username else "")
        self._token: str | None = None

    @property
    def authenticated(self) -> bool:
        return bool(self.client_id and self.client_secret)

    def _request_token(self) -> str:
        basic = base64.b64encode(
            f"{self.client_id}:{self.client_secret}".encode()).decode("ascii")
        try:
            status, body = self.fetch(
                TOKEN_URL,
                headers={"Authorization": "Basic " + basic,
                         "User-Agent": self.user_agent},
                data=b"grant_type=client_credentials")
        except OSError as e:
            raise IngestError(f"reddit OAuth token request failed: {e}") from e
        if status != 200:
            raise IngestError(
                f"POST {TOKEN_URL} returned HTTP {status} -- check "
                "REDDIT_CLIENT_ID/REDDIT_CLIENT_SECRET (must be a 'script' app "
                "from https://www.reddit.com/prefs/apps)")
        try:
            token = json.loads(body).get("access_token")
        except (json.JSONDecodeError, AttributeError):
            token = None
        if not isinstance(token, str) or not token:
            raise IngestError("reddit OAuth token response had no access_token")
        log("ingester: obtained reddit OAuth app-only token (~1h lifetime)")
        return token

    def get_json(self, path: str) -> dict | list:
        """GET a reddit resource by site-relative path with retry/backoff on
        429/5xx/network errors (never parallel, hard rule 6)."""
        last = None
        refreshed = False
        url = path
        for attempt in range(MAX_ATTEMPTS):
            if attempt > 0:
                delay = BACKOFF_S[min(attempt - 1, len(BACKOFF_S) - 1)]
                log(f"ingester: got {last} from reddit, backing off {delay}s "
                    f"(attempt {attempt + 1}/{MAX_ATTEMPTS})", "WARN")
                self.sleep(delay)
            try:
                if self.authenticated:
                    if self._token is None:
                        self._token = self._request_token()
                    url = OAUTH_BASE + path
                    status, body = self.fetch(
                        url, headers={"Authorization": "bearer " + self._token,
                                      "User-Agent": self.user_agent})
                else:
                    url = PUBLIC_BASE + path
                    status, body = self.fetch(url)
            except OSError as e:
                last = f"network error: {e}"
                continue
            if status == 401 and self.authenticated and not refreshed:
                refreshed = True
                self._token = None  # expired app-only token; fetch a fresh one
                last = "401 (token expired, refreshing)"
                continue
            if status == 429 or 500 <= status < 600:
                last = status
                continue
            if status == 403 and not self.authenticated:
                raise IngestError(NO_CREDS_403_HINT)
            if status != 200:
                hint = (" -- check the reddit script-app credentials"
                        if status in (401, 403) else "")
                raise IngestError(f"GET {url} returned HTTP {status}{hint}")
            try:
                return json.loads(body)
            except json.JSONDecodeError as e:
                raise IngestError(f"GET {url} returned unparsable JSON: {e}") from e
        raise IngestError(
            f"GET {url} still failing after {MAX_ATTEMPTS} attempts (last: {last})")


def find_freshest_thread(cfg: dict, fetch=_default_fetch, sleep=time.sleep,
                         client: RedditClient | None = None) -> dict | None:
    """Newest post in the configured subreddit whose title matches any
    configured pattern (case-insensitive substring). One listing request."""
    client = client or RedditClient(fetch=fetch, sleep=sleep)
    sub = cfg["threads"]["subreddit"]
    patterns = [p.lower() for p in cfg["threads"]["title_patterns"]]
    listing = client.get_json(f"/r/{sub}/new.json?limit=50")
    children = listing.get("data", {}).get("children", []) if isinstance(listing, dict) else []
    for child in children:  # new.json is newest-first
        d = child.get("data", {})
        title = (d.get("title") or "").lower()
        if any(pat in title for pat in patterns):
            return {"url": "https://www.reddit.com" + d.get("permalink", ""),
                    "title": d.get("title", "")}
    return None


def fetch_thread(url: str, fetch=_default_fetch, sleep=time.sleep,
                 client: RedditClient | None = None) -> dict:
    """Fetch a Reddit thread's .json and normalize it via core/ingest.py.
    `url` stays the canonical www.reddit.com permalink for traceability; the
    client decides which host actually serves it."""
    client = client or RedditClient(fetch=fetch, sleep=sleep)
    json_url = url if url.rstrip("/").endswith(".json") else url.rstrip("/") + ".json"
    data = client.get_json(_reddit_path(json_url))
    post, comments = core_ingest.normalize_reddit_listing(data)
    return {"fetched_at": utc_now_iso(), "source": url, "source_type": "reddit_json",
            "title": post["title"], "selftext": post["selftext"], "comments": comments}


def load_thread_from_file(path: str | Path) -> dict:
    """Load a saved Reddit-JSON file (e.g. the test fixture) into the same
    normalized shape."""
    raw = Path(path).read_text(encoding="utf-8")
    data = json.loads(raw)
    post, comments = core_ingest.normalize_reddit_listing(data)
    if not comments and not post["title"]:
        raise IngestError(f"{path}: no Reddit thread structure found")
    return {"fetched_at": utc_now_iso(), "source": f"file://{Path(path).resolve()}",
            "source_type": "reddit_json", "title": post["title"],
            "selftext": post["selftext"], "comments": comments}


# ---------------------------------------------------------------------------
# Extraction (core does the work; we record the method)
# ---------------------------------------------------------------------------

def extract_claims(thread: dict, no_llm: bool = False) -> tuple[list[dict], str]:
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if api_key and not no_llm:
        try:
            return core_ingest.llm_extract(thread, api_key), "llm"
        except Exception as e:
            log(f"ingester: LLM extraction failed ({e}); falling back to heuristics", "WARN")
    elif not api_key and not no_llm:
        log("ingester: ANTHROPIC_API_KEY not set -- using heuristic extraction", "WARN")
    return core_ingest.heuristic_extract(thread), "heuristic"


# ---------------------------------------------------------------------------
# The deterministic model (lifted from core/ingest.py cmd_estimate)
# ---------------------------------------------------------------------------

def estimate_from_claims(claims: list[dict], players: list[str],
                         constants: dict | None = None) -> dict:
    """claims -> p_elim per player. Logic lifted line-for-line from
    core/ingest.py cmd_estimate, with the module constants replaced by the
    config "model" dict (same defaults => same numbers). Claims must already
    be canonicalized; targets not in `players` are ignored here.

    Returns {"p", "tier", "reasoning", "demoted", "conflicts",
    "nominees", "vetoed"} -- demoted holds the claim dicts the
    block-consistency guard excluded (hard rule 4: stored, flagged, unused).
    """
    c = {**config_mod.MODEL_DEFAULTS, **(constants or {})}
    claims = [cl for cl in claims if cl.get("target") in players]

    # ---- establish the block (nominees), veto adjustments ----
    nominees: set = set()
    for cl in claims:
        if cl["type"] == "nomination" and cl.get("nominees"):
            nominees = {n for n in cl["nominees"] if n in players}  # latest wins
    vetoed = {cl["target"] for cl in claims
              if cl["type"] == "veto" and cl.get("direction") == "safe"}
    nominees -= vetoed

    def latest(cands):
        return max(cands, key=lambda x: x.get("ts") or 0) if cands else None

    vote_claims = [x for x in claims if x["type"] == "vote_count" and x["direction"] == "eliminated"]
    plan_claims = [x for x in claims if x["type"] == "plan" and x["direction"] == "eliminated"]

    reasoning, demoted, conflicts = [], [], []

    # BLOCK-CONSISTENCY GUARD (hard rule 4): only nominees can be evicted
    # absent a twist; off-block plan/vote claims are demoted, not trusted.
    if nominees:
        for pool_name, pool in (("vote_count", vote_claims), ("plan", plan_claims)):
            off = [x for x in pool if x["target"] not in nominees]
            on = [x for x in pool if x["target"] in nominees]
            for x in off:
                demoted.append(x)
                reasoning.append(f"!! demoted off-block {pool_name} claim vs {x['target']} "
                                 f"(not a nominee -- likely sarcasm/misread): "
                                 f"\"{str(x.get('quote', ''))[:70]}\"")
            if pool_name == "vote_count":
                vote_claims = on
            else:
                plan_claims = on

    # Recency rule: conflicting T1 vote counts -> latest wins, conflict logged.
    if len(vote_claims) > 1:
        variants = {(x["target"], x.get("count_against"), x.get("count_for"))
                    for x in vote_claims}
        if len(variants) > 1:
            w = latest(vote_claims)
            conflicts.append(f"{len(vote_claims)} conflicting vote counts {sorted(variants)}; "
                             f"latest wins: {w['target']} "
                             f"{w.get('count_against')}-{w.get('count_for')}")

    p: dict = {}
    tier: dict = {}

    v = latest(vote_claims)
    if v:
        margin = (v.get("count_against") or 0) - (v.get("count_for") or 0)
        pe = min(c["T1_BASE"] + max(margin, 0) * c["T1_MARGIN_BONUS"], c["T1_CAP"])
        if v.get("credibility") != "feeds":
            pe -= 0.05  # secondhand tally: trust it a bit less
        p[v["target"]] = pe
        tier[v["target"]] = "T1"
        reasoning.append(f"T1 vote count vs {v['target']}: "
                         f"{v.get('count_against')}-{v.get('count_for')} "
                         f"({v.get('credibility')}) -> {pe:.2f}   "
                         f"\"{str(v.get('quote', ''))[:80]}\"")
    else:
        pl = plan_claims and latest(plan_claims)
        if pl:
            corrob = sum(1 for x in plan_claims
                         if x["target"] == pl["target"] and x["author"] != pl["author"])
            pe = min(c["T2_BASE"] + corrob * c["T2_CORROB_BONUS"], c["T2_CAP"])
            if pl.get("credibility") == "speculation":
                pe -= 0.10
            p[pl["target"]] = pe
            tier[pl["target"]] = "T2"
            reasoning.append(f"T2 plan vs {pl['target']} (+{corrob} corroboration) -> {pe:.2f}   "
                             f"\"{str(pl.get('quote', ''))[:80]}\"")

    # ---- distribute the remaining probability mass ----
    committed = sum(p.values())
    remaining = max(1.0 - committed, 0.0)
    others = [x for x in players if x not in p]
    on_block_others = [x for x in others if x in nominees]
    off_block = [x for x in others if x not in nominees]

    if nominees and on_block_others:
        block_mass = remaining * c["T3_BLOCK_SHARE"] if off_block else remaining
        sent = {x: 1.0 for x in on_block_others}
        for cl in claims:
            if cl["type"] == "sentiment" and cl["target"] in sent:
                sent[cl["target"]] *= (1.5 if cl["direction"] == "eliminated" else 0.6)
        stot = sum(sent.values())
        for x in on_block_others:
            share = c["T4_SHRINK"] * (1 / len(on_block_others)) \
                + (1 - c["T4_SHRINK"]) * (sent[x] / stot)
            p[x] = block_mass * share
            tier[x] = "T3"
        remaining -= block_mass
        reasoning.append(f"T3 block share: {block_mass:.2f} split over "
                         f"{', '.join(on_block_others)} (sentiment-tilted, "
                         f"shrunk {c['T4_SHRINK']:.0%} toward uniform)")

    pool = off_block if (nominees and on_block_others) else others
    if pool:
        for x in pool:
            p[x] = remaining / len(pool)
            tier[x] = "T4"
        reasoning.append(f"residual {remaining:.2f} spread over {len(pool)} "
                         f"{'off-block' if nominees else 'unclaimed'} players (twist/renom risk)")

    # floors/ceils + renormalize (hard rule 5: never 0, never 1)
    for x in players:
        p[x] = min(max(p.get(x, c["FLOOR"]), c["FLOOR"]), c["CEIL"])
        tier.setdefault(x, "T4")
    tot = sum(p.values())
    p = {x: v / tot for x, v in p.items()}

    return {"p": p, "tier": tier, "reasoning": reasoning, "demoted": demoted,
            "conflicts": conflicts, "nominees": nominees, "vetoed": vetoed}


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def _canonicalize(store: Store, claims: list[dict]) -> list[dict]:
    """Resolve claim targets/nominees to canonical player names via the
    players table (aliases included). Unresolved targets stay as-is: the
    claim is still stored for traceability, just unused by the estimate."""
    out = []
    for cl in claims:
        cl = dict(cl)
        canon = store.canonical_player(str(cl.get("target", "")))
        if canon:
            cl["target"] = canon
        if cl.get("nominees"):
            cl["nominees"] = [store.canonical_player(str(n)) or n for n in cl["nominees"]]
        out.append(cl)
    return out


def _save_raw_thread(thread: dict) -> str:
    THREADS_DIR.mkdir(parents=True, exist_ok=True)
    slug = hashlib.sha1(thread["source"].encode()).hexdigest()[:12]
    path = THREADS_DIR / f"{slug}.json"
    path.write_text(json.dumps(thread, indent=1), encoding="utf-8")
    return str(path.relative_to(REPO_ROOT))


def ingest_once(cfg: dict, store: Store, *, from_file: str | None = None,
                no_llm: bool = False, dry_run: bool = False,
                fetch=_default_fetch, sleep=time.sleep) -> dict:
    """One ingest run: thread -> claims -> estimate -> stored rows.
    Returns a summary dict (thread_id/estimate ids are None on dry runs)."""
    # 1. obtain a normalized thread
    if from_file:
        thread = load_thread_from_file(from_file)
    else:
        client = RedditClient(fetch=fetch, sleep=sleep)  # one client => one token
        if not client.authenticated:
            log("ingester: REDDIT_CLIENT_ID/REDDIT_CLIENT_SECRET not set -- "
                "trying the deprecated public .json endpoint", "WARN")
        found = find_freshest_thread(cfg, client=client)
        if not found:
            raise IngestError(
                f"no thread matching {cfg['threads']['title_patterns']} in "
                f"r/{cfg['threads']['subreddit']}")
        log(f"ingester: freshest matching thread: {found['title']!r} ({found['url']})")
        thread = fetch_thread(found["url"], client=client)

    # 2. extract claims (LLM if key present, else heuristics; method recorded)
    raw_claims, method = extract_claims(thread, no_llm=no_llm)

    # 3. canonicalize against the players table (aliases included)
    players = [pl["name"] for pl in store.fetch_all("players") if pl["active"]]
    if len(players) < 2:
        raise IngestError("players table has fewer than 2 active players -- "
                          "seed it first (scripts/seed_bb28_players.py)")
    claims = _canonicalize(store, raw_claims)

    # 4. persist thread + claims (before estimating, so demotions can be flagged)
    thread_id = None
    if not dry_run:
        raw_path = _save_raw_thread(thread)
        existing = next((t for t in store.fetch_all("threads")
                         if t["url"] == thread["source"]), None)
        thread_id = existing["id"] if existing else store.add_thread(
            thread["source"], thread["title"], thread["fetched_at"], raw_path)
        for cl in claims:
            cl["_row_id"] = store.add_claim(
                thread_id, type=cl.get("type"), target=str(cl.get("target")),
                direction=cl.get("direction"), count_against=cl.get("count_against"),
                count_for=cl.get("count_for"), nominees=cl.get("nominees"),
                quote=cl.get("quote"), author=cl.get("author"),
                comment_ts=cl.get("ts"), credibility=cl.get("credibility"),
                method=method)

    # 5. run the deterministic model with the config constants
    result = estimate_from_claims(claims, players, cfg["model"])

    for line in result["conflicts"]:
        log(f"ingester: vote-count conflict: {line}", "WARN")

    # 6. flag demotions + store one estimate row per player
    constants_version = cfg["model"]["constants_version"]
    ts = utc_now_iso()
    estimate_ids = {}
    if not dry_run:
        for cl in result["demoted"]:
            if "_row_id" in cl:
                store.set_claim_demoted(cl["_row_id"])
        for player, prob in result["p"].items():
            claim_ids = [cl["_row_id"] for cl in claims if "_row_id" in cl
                         and (cl.get("target") == player
                              or (cl.get("nominees") and player in cl["nominees"]))]
            estimate_ids[player] = store.add_estimate(
                player, prob, result["tier"][player], claim_ids, constants_version, ts)
        log(f"ingester: stored {len(claims)} claims ({method}) and "
            f"{len(estimate_ids)} estimates (constants {constants_version}) "
            f"from {thread['source']}")

    return {"thread_id": thread_id, "method": method, "claims": claims,
            "result": result, "estimate_ids": estimate_ids,
            "constants_version": constants_version, "ts": ts}


def print_report(summary: dict) -> None:
    r = summary["result"]
    print(f"\n=== INGEST ESTIMATE ({len(summary['claims'])} claims, "
          f"{summary['method']} extraction, constants {summary['constants_version']}) ===\n")
    if r["nominees"]:
        print(f"  block (post-veto): {', '.join(sorted(r['nominees']))}"
              + (f"   [veto: {', '.join(sorted(r['vetoed']))} safe]" if r["vetoed"] else ""))
    for line in r["reasoning"]:
        print("  " + line)
    print(f"\n  {'player':<18} {'tier':<5} {'my p_elim':>10}")
    print("  " + "-" * 36)
    for x in sorted(r["p"], key=lambda x: -r["p"][x]):
        print(f"  {x:<18} {r['tier'][x]:<5} {r['p'][x]:>9.1%}")
    print("\n  CAVEATS: probabilities come from the config model constants and are")
    print("  UNCALIBRATED until the calibration report says otherwise. Spot-check")
    print("  the quoted evidence above before acting on anything.\n")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.ingester",
                                 description="Spoiler-thread ingestion (one run)")
    ap.add_argument("--from-file", help="saved reddit-json thread instead of fetching")
    ap.add_argument("--no-llm", action="store_true", help="force heuristic extraction")
    ap.add_argument("--dry-run", action="store_true", help="print, write nothing")
    ap.add_argument("--config", help="config path (default: config.json)")
    ap.add_argument("--db", help="database path (default: data/edgewatch.db)")
    args = ap.parse_args(argv)

    try:
        cfg = config_mod.load_config(args.config)
    except config_mod.ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    with Store(args.db or DEFAULT_DB_PATH) as store:
        try:
            summary = ingest_once(cfg, store, from_file=args.from_file,
                                  no_llm=args.no_llm, dry_run=args.dry_run)
        except IngestError as e:
            log(f"ingester: {e}", "ERROR")
            print(f"error: {e}", file=sys.stderr)
            return 2
    print_report(summary)
    if args.dry_run:
        print("  (dry run: nothing was written)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
