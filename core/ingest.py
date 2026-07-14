#!/usr/bin/env python3
"""
ingest.py -- turn public spoiler chatter into YOUR p_elim numbers.

This is the information edge of the whole strategy: casual bettors don't read
live-feed update threads or spoiler subreddits; you do (via this tool). The
pipeline turns a messy comment thread into a probability you can defend:

  fetch    ->  pull a Reddit thread (public .json endpoint, no auth) or load
               a saved file, into a normalized thread.json
  extract  ->  turn comments into STRUCTURED CLAIMS, each with a quote:
               vote counts, nominations, veto results, "house is voting X out"
               plans, and plain sentiment. Uses the Anthropic API if
               ANTHROPIC_API_KEY is set (much better), else a regex/keyword
               heuristic fallback (crude but dependency-free).
  estimate ->  deterministically map claims -> p_elim per player, with the
               reasoning printed and every number traceable to quoted evidence.
               Optionally emit ready-to-paste calibration.py add commands and a
               field.json-compatible file for montecarlo.py.

DIVISION OF LABOR (this is deliberate):
  * The LLM only EXTRACTS claims. It never sets probabilities.
  * Probabilities come from the constants below (T1_BASE etc.). They are
    guesses until calibration.py says otherwise -- tuning THOSE numbers on a
    season of logged calls is where accuracy actually comes from.

EVIDENCE TIERS (strongest wins; recency breaks ties within a tier):
  T1 confirmed vote count      "feeds show it's locked 6-1 against Bob"
  T2 reported plan/majority    "the house is voting Bob out"
  T3 on the block / nominated  "noms are Bob and Carol"
  T4 sentiment only            "Bob is toast this week"

Politeness/ToS: fetch hits Reddit's public .json endpoint with a custom UA,
one request per call. Keep it to your own research cadence; don't hammer it.

No third-party dependencies. Usage:
  python ingest.py fetch --url https://www.reddit.com/r/BigBrother/comments/XXXX/... --out thread.json
  python ingest.py fetch --from-file saved_thread.json --out thread.json
  python ingest.py extract thread.json --out evidence.json            # LLM if key set
  python ingest.py extract thread.json --out evidence.json --no-llm   # force heuristics
  python ingest.py estimate evidence.json --players Ava,Ben,Cleo,Dax,Eli,Fern
  python ingest.py estimate evidence.json --players ... --market field.json --emit-calib --emit-field my_field.json
"""

import argparse
import json
import math
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# TUNABLE CONSTANTS -- these ARE the model. Calibrate them with calibration.py.
# After a season of logged calls, check the reliability table: if your T1 calls
# hit 99% instead of 92%, raise T1_BASE; if plans flip more than you thought,
# lower T2_BASE. This feedback loop is the entire point.
# ---------------------------------------------------------------------------
T1_BASE = 0.92          # confirmed vote count against a player
T1_MARGIN_BONUS = 0.01  # per vote of margin, capped below
T1_CAP = 0.96           # never more certain than this -- flips/twists exist
T2_BASE = 0.78          # credible "house is voting X out" plan, no count yet
T2_CORROB_BONUS = 0.02  # per independent corroborating claim
T2_CAP = 0.88
T3_BLOCK_SHARE = 0.85   # prob the elimination comes from the current nominees
T4_SHRINK = 0.5         # sentiment shrinkage toward uniform (1 = ignore sentiment)
TWIST_RESIDUAL = 0.04   # prob mass reserved for off-block chaos (renoms, twists)
FLOOR = 0.01            # nobody is ever 0 or 1
CEIL = 0.97

ANTHROPIC_MODEL = os.environ.get("INGEST_MODEL", "claude-sonnet-4-6")
MAX_THREAD_CHARS = 30000  # top-scored comments kept up to this budget for the LLM


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ===========================================================================
# FETCH
# ===========================================================================

def normalize_reddit_listing(data):
    """Walk Reddit's .json structure into a flat [{author, body, score, ts}]."""
    comments = []
    post = {"title": "", "selftext": ""}

    def walk(node):
        if isinstance(node, list):
            for x in node:
                walk(x)
            return
        if not isinstance(node, dict):
            return
        kind = node.get("kind")
        d = node.get("data", {})
        if kind == "t3":
            post["title"] = d.get("title", "") or post["title"]
            post["selftext"] = d.get("selftext", "") or post["selftext"]
        if kind == "t1":
            body = d.get("body", "")
            if body and body not in ("[deleted]", "[removed]"):
                comments.append({
                    "author": d.get("author", "?"),
                    "body": body,
                    "score": int(d.get("score", 0) or 0),
                    "ts": float(d.get("created_utc", 0) or 0),
                })
        replies = d.get("replies")
        if isinstance(replies, dict):
            walk(replies)
        children = d.get("children")
        if isinstance(children, list):
            walk(children)

    walk(data)
    return post, comments


def cmd_fetch(args):
    if args.from_file:
        with open(args.from_file, "rb") as f:
            raw = f.read().decode("utf-8", errors="replace")
    elif args.url:
        url = args.url
        if "reddit.com" in url and not url.rstrip("/").endswith(".json"):
            url = url.rstrip("/") + ".json"
        req = urllib.request.Request(url, headers={
            "User-Agent": "prediction-research-tool/0.1 (personal, low-volume)"
        })
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    else:
        sys.exit("error: provide --url or --from-file")

    # Try to parse as Reddit JSON; fall back to treating it as raw text.
    try:
        data = json.loads(raw)
        post, comments = normalize_reddit_listing(data)
        if not comments and not post["title"]:
            raise ValueError("no reddit structure found")
        source_type = "reddit_json"
    except (json.JSONDecodeError, ValueError):
        post = {"title": args.from_file or args.url or "raw", "selftext": ""}
        # Raw text mode: each paragraph becomes a pseudo-comment.
        comments = [{"author": "?", "body": chunk.strip(), "score": 0, "ts": 0}
                    for chunk in re.split(r"\n\s*\n", raw) if chunk.strip()]
        source_type = "raw_text"

    thread = {
        "fetched_at": now(),
        "source": args.url or args.from_file,
        "source_type": source_type,
        "title": post["title"],
        "selftext": post["selftext"],
        "comments": comments,
    }
    with open(args.out, "w") as f:
        json.dump(thread, f, indent=1)
    print(f"saved {len(comments)} comments -> {args.out}  ({source_type})")


# ===========================================================================
# EXTRACT
# ===========================================================================

CLAIM_TYPES = ("vote_count", "plan", "nomination", "veto", "sentiment")

EXTRACT_PROMPT = """You are extracting structured claims from a reality-TV spoiler discussion thread.

Return ONLY a JSON array (no prose, no markdown fences). Each element:
{
  "type": one of "vote_count" | "plan" | "nomination" | "veto" | "sentiment",
  "target": player name the claim is about,
  "direction": "eliminated" or "safe",
  "count_against": integer or null,   // for vote_count: votes to evict the target
  "count_for": integer or null,       // for vote_count: votes to keep the target
  "nominees": [names] or null,        // for nomination claims
  "quote": the exact text span supporting this claim,
  "author": comment author,
  "ts": comment timestamp (number, copy from input),
  "credibility": "feeds" | "secondhand" | "speculation"
     // "feeds" = the author cites live feeds / direct observation
}

Rules:
- Only extract claims actually supported by the quoted text. No inference beyond it.
- Vote counts must have explicit numbers in the quote.
- Sarcasm/jokes are NOT claims. Fan wishes ("I hope X goes") are sentiment at most.
- If nominees are stated, emit ONE nomination claim listing them.

THREAD:
"""


def heuristic_extract(thread):
    """Regex/keyword fallback. Crude on purpose -- prefer the LLM path.
    Known blind spots: sarcasm, negation ('no way Bob goes home'), nicknames,
    quotes of other people's wrong takes. Treat its output as T-half-a-tier
    weaker than the same claim from the LLM path."""
    claims = []
    vote_pat = re.compile(r"(\d+)\s*[-–to]+\s*(\d+)")
    for c in thread["comments"]:
        body = c["body"]
        low = body.lower()
        base = {"author": c["author"], "ts": c["ts"], "quote": body[:200]}
        cred = "feeds" if re.search(r"\bfeeds?\b|\bflashback\b|\bcams?\b", low) else "secondhand"

        # vote counts: a tally near vote/evict language
        if re.search(r"\bvot|\bevict", low):
            m = vote_pat.search(body)
            if m:
                a, b = int(m.group(1)), int(m.group(2))
                # who is it against? look for "against X" / "to evict X" / "X is going"
                tgt = None
                tm = re.search(r"(?:against|evict(?:ing)?|out)\s+([A-Z][a-z]+)", body)
                if not tm:
                    tm = re.search(r"([A-Z][a-z]+)\s+(?:is|'s)\s+(?:going home|gone|getting evicted)", body)
                if tm:
                    tgt = tm.group(1)
                if tgt:
                    claims.append({**base, "type": "vote_count", "target": tgt,
                                   "direction": "eliminated",
                                   "count_against": max(a, b), "count_for": min(a, b),
                                   "nominees": None, "credibility": cred})
                    continue

        # plans: "house is voting X out", "X is going home"
        pm = re.search(r"(?:house is voting|voting out|sending home)\s+([A-Z][a-z]+)", body)
        if not pm:
            pm = re.search(r"([A-Z][a-z]+)\s+is\s+(?:going home|getting evicted|toast|done)", body)
        if pm:
            claims.append({**base, "type": "plan", "target": pm.group(1),
                           "direction": "eliminated", "count_against": None,
                           "count_for": None, "nominees": None, "credibility": cred})
            continue

        # nominations: "noms are X and Y" (a comment can hold several claim types,
        # so nomination/veto/sentiment checks don't short-circuit each other)
        nm = re.search(r"[Nn]om(?:s|inations?|inees)?\s+(?:are|:)?\s+([A-Z][a-z]+)\s+(?:and|&|\+)\s+([A-Z][a-z]+)", body)
        if nm:
            claims.append({**base, "type": "nomination", "target": nm.group(1),
                           "direction": "eliminated", "count_against": None, "count_for": None,
                           "nominees": [nm.group(1), nm.group(2)], "credibility": cred})

        # veto: "X won the veto / used the veto on Y"
        vm = re.search(r"([A-Z][a-z]+)\s+(?:won|wins|used)\s+(?:the\s+)?veto", body)
        if vm:
            claims.append({**base, "type": "veto", "target": vm.group(1),
                           "direction": "safe", "count_against": None, "count_for": None,
                           "nominees": None, "credibility": cred})

        # sentiment: weak directional language
        sm = re.search(r"([A-Z][a-z]+)\s+(?:is in trouble|is in danger|has no shot|is safe|survives)", body)
        if sm:
            direction = "safe" if re.search(r"is safe|survives", body) else "eliminated"
            claims.append({**base, "type": "sentiment", "target": sm.group(1),
                           "direction": direction, "count_against": None, "count_for": None,
                           "nominees": None, "credibility": "speculation"})
    return claims


def llm_extract(thread, api_key):
    """Anthropic API extraction. Sends top-scored comments up to a char budget."""
    ranked = sorted(thread["comments"], key=lambda c: -c["score"])
    buf, used = [], 0
    for c in ranked:
        line = json.dumps({"author": c["author"], "score": c["score"],
                           "ts": c["ts"], "body": c["body"]})
        if used + len(line) > MAX_THREAD_CHARS:
            break
        buf.append(line)
        used += len(line)
    payload = {
        "model": ANTHROPIC_MODEL,
        "max_tokens": 4000,
        "messages": [{"role": "user",
                      "content": EXTRACT_PROMPT + f"title: {thread['title']}\n" + "\n".join(buf)}],
    }
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "x-api-key": api_key,
                 "anthropic-version": "2023-06-01"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read())
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    claims = json.loads(text)
    if not isinstance(claims, list):
        raise ValueError("LLM did not return a JSON array")
    # Sanity-filter: drop malformed entries rather than crashing.
    ok = []
    for cl in claims:
        if isinstance(cl, dict) and cl.get("type") in CLAIM_TYPES and cl.get("target"):
            ok.append(cl)
    return ok


def cmd_extract(args):
    with open(args.path) as f:
        thread = json.load(f)
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    method = "heuristic"
    if api_key and not args.no_llm:
        try:
            claims = llm_extract(thread, api_key)
            method = "llm"
        except Exception as e:
            print(f"warning: LLM extraction failed ({e}); falling back to heuristics.", file=sys.stderr)
            claims = heuristic_extract(thread)
    else:
        if not api_key and not args.no_llm:
            print("note: ANTHROPIC_API_KEY not set -- using heuristic extraction "
                  "(cruder; set the key for better results).", file=sys.stderr)
        claims = heuristic_extract(thread)

    out = {"extracted_at": now(), "method": method,
           "source": thread.get("source"), "claims": claims}
    with open(args.out, "w") as f:
        json.dump(out, f, indent=1)
    counts = {}
    for cl in claims:
        counts[cl["type"]] = counts.get(cl["type"], 0) + 1
    summary = ", ".join(f"{v} {k}" for k, v in sorted(counts.items())) or "none"
    print(f"extracted {len(claims)} claims ({summary}) via {method} -> {args.out}")


# ===========================================================================
# ESTIMATE
# ===========================================================================

def canon(name, players):
    for p in players:
        if p.lower() == str(name).lower():
            return p
    return None


def cmd_estimate(args):
    with open(args.path) as f:
        ev = json.load(f)
    players = [p.strip() for p in args.players.split(",") if p.strip()]
    if len(players) < 2:
        sys.exit("error: --players needs at least two comma-separated names")

    claims = []
    for cl in ev["claims"]:
        t = canon(cl.get("target"), players)
        if t is None:
            continue
        cl = dict(cl, target=t)
        if cl.get("nominees"):
            cl["nominees"] = [c for c in (canon(x, players) for x in cl["nominees"]) if c]
        claims.append(cl)

    print(f"\n=== ESTIMATE from {len(claims)} matched claims "
          f"({ev.get('method','?')} extraction) ===\n")

    # ---- establish the block (nominees), veto adjustments ----
    nominees = set()
    for cl in claims:
        if cl["type"] == "nomination" and cl.get("nominees"):
            nominees = set(cl["nominees"])  # latest nomination claim wins
    vetoed = {cl["target"] for cl in claims if cl["type"] == "veto" and cl.get("direction") == "safe"}
    nominees -= vetoed
    if nominees:
        print(f"  block (post-veto): {', '.join(sorted(nominees))}"
              + (f"   [veto: {', '.join(sorted(vetoed))} safe]" if vetoed else ""))

    # ---- strongest evidence wins; recency breaks ties ----
    def latest(cands):
        return max(cands, key=lambda c: c.get("ts") or 0) if cands else None

    vote_claims = [c for c in claims if c["type"] == "vote_count" and c["direction"] == "eliminated"]
    plan_claims = [c for c in claims if c["type"] == "plan" and c["direction"] == "eliminated"]

    # BLOCK-CONSISTENCY GUARD: only nominees can be evicted (absent a twist).
    # A plan/vote claim targeting someone off the block contradicts stronger
    # structural evidence -- usually sarcasm, negation, or a stale comment the
    # extractor misread. Prefer on-block claims; if only off-block ones exist,
    # warn and ignore them rather than trust them.
    if nominees:
        for pool_name, pool in (("vote_count", vote_claims), ("plan", plan_claims)):
            off = [c for c in pool if c["target"] not in nominees]
            on = [c for c in pool if c["target"] in nominees]
            for c in off:
                print(f"  !! ignoring off-block {pool_name} claim vs {c['target']} "
                      f"(not a nominee -- likely sarcasm/misread): \"{c['quote'][:70]}\"")
            if pool_name == "vote_count":
                vote_claims = on
            else:
                plan_claims = on

    p = {}
    reasoning = []

    v = latest(vote_claims)
    if v:
        margin = (v.get("count_against") or 0) - (v.get("count_for") or 0)
        pe = min(T1_BASE + max(margin, 0) * T1_MARGIN_BONUS, T1_CAP)
        if v.get("credibility") != "feeds":
            pe -= 0.05  # secondhand tally: trust it a bit less
        p[v["target"]] = pe
        reasoning.append(f"T1 vote count vs {v['target']}: "
                         f"{v.get('count_against')}-{v.get('count_for')} "
                         f"({v.get('credibility')}) -> {pe:.2f}   \"{v['quote'][:80]}\"")
    else:
        pl = plan_claims and latest(plan_claims)
        if pl:
            corrob = sum(1 for c in plan_claims
                         if c["target"] == pl["target"] and c["author"] != pl["author"])
            pe = min(T2_BASE + corrob * T2_CORROB_BONUS, T2_CAP)
            if pl.get("credibility") == "speculation":
                pe -= 0.10
            p[pl["target"]] = pe
            reasoning.append(f"T2 plan vs {pl['target']} (+{corrob} corroboration) -> {pe:.2f}   "
                             f"\"{pl['quote'][:80]}\"")

    # ---- distribute the remaining probability mass ----
    committed = sum(p.values())
    remaining = max(1.0 - committed, 0.0)
    others = [x for x in players if x not in p]

    on_block_others = [x for x in others if x in nominees]
    off_block = [x for x in others if x not in nominees]

    if nominees and on_block_others:
        # remaining mass goes mostly to the block; a slice is reserved for
        # off-block chaos (renoms, twists) so nobody off the block is ever ~0.
        block_mass = remaining * T3_BLOCK_SHARE if off_block else remaining
        # sentiment tilts within the block
        sent = {x: 1.0 for x in on_block_others}
        for cl in claims:
            if cl["type"] == "sentiment" and cl["target"] in sent:
                sent[cl["target"]] *= (1.5 if cl["direction"] == "eliminated" else 0.6)
        # shrink toward uniform: sentiment is the weakest evidence
        stot = sum(sent.values())
        for x in on_block_others:
            share = T4_SHRINK * (1 / len(on_block_others)) + (1 - T4_SHRINK) * (sent[x] / stot)
            p[x] = block_mass * share
        remaining -= block_mass
        reasoning.append(f"T3 block share: {block_mass:.2f} split over {', '.join(on_block_others)}"
                         f" (sentiment-tilted, shrunk {T4_SHRINK:.0%} toward uniform)")

    pool = off_block if (nominees and on_block_others) else others
    if pool:
        for x in pool:
            p[x] = remaining / len(pool)
        reasoning.append(f"residual {remaining:.2f} spread over {len(pool)} "
                         f"{'off-block' if nominees else 'unclaimed'} players (twist/renom risk)")

    # floors/ceils + renormalize
    for x in players:
        p[x] = min(max(p.get(x, FLOOR), FLOOR), CEIL)
    tot = sum(p.values())
    p = {x: v / tot for x, v in p.items()}

    print()
    for line in reasoning:
        print("  " + line)
    print(f"\n  {'player':<8} {'my p_elim':>10}")
    print("  " + "-" * 20)
    for x in sorted(players, key=lambda x: -p[x]):
        print(f"  {x:<8} {p[x]:>9.1%}")

    # ---- optional: market comparison + calibration commands ----
    market = None
    if args.market:
        with open(args.market) as f:
            mkt_field = json.load(f)
        market = {}
        for row in mkt_field:
            c = canon(row.get("name"), players)
            if c:
                market[c] = row["p_elim"]

    if market and args.emit_calib:
        wk = args.week_id or datetime.now().strftime("wk%U")
        print("\n  paste-ready calibration.py commands (edge = you - market):")
        for x in sorted(players, key=lambda x: -abs(p[x] - market.get(x, p[x]))):
            if x not in market:
                continue
            edge = p[x] - market[x]
            flag = "  <-- actionable" if abs(edge) >= 0.05 else ""
            print(f"  python calibration.py add --id {args.show}-{wk}-elim-{x.lower()} "
                  f"--p {p[x]:.2f} --mkt {market[x]:.2f} "
                  f"--note \"ingest {ev.get('method','?')} {now()[:10]}\"{flag}")

    if args.emit_field:
        rows = []
        for x in players:
            row = {"name": x, "p_elim": round(p[x], 4)}
            if market and x in market:
                row["p_win"] = None  # fill from the winner market yourself
            rows.append(row)
        with open(args.emit_field, "w") as f:
            json.dump(rows, f, indent=1)
        print(f"\n  wrote {args.emit_field} (your p_elim as the field -- run montecarlo.py "
              f"on it after adding p_win from the winner market)")

    print("\n  CAVEATS: these probabilities come from the constants at the top of this")
    print("  file. They are UNCALIBRATED until calibration.py's reliability table says")
    print("  otherwise. Heuristic extraction misses sarcasm/negation -- prefer the LLM")
    print("  path, and always spot-check the quoted evidence above before acting.\n")


def main():
    ap = argparse.ArgumentParser(description="Ingest spoiler threads into p_elim estimates.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("fetch", help="fetch a Reddit thread or load a saved file")
    f.add_argument("--url", help="reddit thread url (public .json endpoint used)")
    f.add_argument("--from-file", help="saved thread json or raw text file")
    f.add_argument("--out", required=True)
    f.set_defaults(func=cmd_fetch)

    e = sub.add_parser("extract", help="thread.json -> structured claims")
    e.add_argument("path")
    e.add_argument("--out", required=True)
    e.add_argument("--no-llm", action="store_true", help="force heuristic extraction")
    e.set_defaults(func=cmd_extract)

    s = sub.add_parser("estimate", help="claims -> p_elim per player")
    s.add_argument("path")
    s.add_argument("--players", required=True, help="comma-separated current field")
    s.add_argument("--market", help="field.json with the market's p_elim (for comparison)")
    s.add_argument("--emit-calib", action="store_true", help="print calibration.py add commands")
    s.add_argument("--emit-field", help="write your p_elim as a field.json for montecarlo.py")
    s.add_argument("--show", default="show", help="show tag for calibration ids (e.g. bb26)")
    s.add_argument("--week-id", help="week tag for calibration ids (default: wk<num>)")
    s.set_defaults(func=cmd_estimate)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
