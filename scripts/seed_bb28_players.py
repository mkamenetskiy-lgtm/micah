#!/usr/bin/env python3
"""Seed the players table with the Big Brother 28 field.

Run from the repo root:  python3 scripts/seed_bb28_players.py
Idempotent: players already in the table are left untouched.

Field as of 2026-07-14 (CBS cast reveal + premiere coverage): 14 originals
(Yash Patel replaced Levi Banks pre-premiere) plus premiere additions Angela
Murray, Rick Devens, and Dee Valladares. Rachel Reilly entered and exited in
the premiere Time Trip twist, so she is seeded inactive.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.store import Store  # noqa: E402

CAST = [
    # (canonical name, active, aliases -- documented nicknames only)
    ("Ashley Trail",     1, ["Ashley"]),
    ("Barrett Pfeiffer", 1, ["Barrett"]),
    ("Chuck Anyanwu",    1, ["Chuck", "Chuk", "Chuk Anyanwu"]),  # Kalshi spells it Chuk
    ("Drew Campbell",    1, ["Drew"]),
    ("Haley Thogmartin", 1, ["Haley"]),
    ("Jason de Puy",     1, ["Jason"]),
    ("Kamuela Kirk",     1, ["Kamu", "Kamuela", "Kamu Kirk"]),   # Kalshi subtitle
    ("LaTrice Verrett",  1, ["LaTrice"]),
    ("Lyric Medeiros",   1, ["Lyric"]),
    ("Mallory Aurichio", 1, ["Mallory"]),
    ("Melody Morris",    1, ["Melody"]),
    ("Rome Seymour",     1, ["Rome"]),
    ("Taylor Brown",     1, ["Taylor"]),
    ("Yash Patel",       1, ["Yash"]),
    ("Angela Murray",    1, ["Angela"]),
    ("Rick Devens",      1, ["Rick", "Devens"]),
    ("Dee Valladares",   1, ["Dee"]),
    ("Rachel Reilly",    0, ["Rachel"]),
]


def main():
    with Store() as s:
        existing = {p["name"] for p in s.fetch_all("players")}
        added = 0
        for name, active, aliases in CAST:
            if name not in existing:
                s.add_player(name, active=bool(active), aliases=aliases)
                added += 1
        print(f"seeded {added} new player(s); table now:")
        print(f"{'#':>2}  {'player':<18} {'active':<7} aliases")
        print("-" * 55)
        for p in s.fetch_all("players"):
            print(f"{p['id']:>2}  {p['name']:<18} {'yes' if p['active'] else 'NO':<7} "
                  f"{', '.join(p['aliases'])}")


if __name__ == "__main__":
    main()
