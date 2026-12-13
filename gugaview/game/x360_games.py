"""Which Xbox 360 profile a menu file belongs to (by file name / original PE name), and the list of profiles."""
import re

# profile module -> name patterns (checked against the .xex file name and the PE name inside it)
GAMES = [
    ("bo2_tu18", r"bo2|black ?ops ?(2|ii)|t6"),
    ("cod4_x360", r"cod ?4|call of duty ?4|\bmw1\b"),
    ("bo1_tu11", r"bo1|black ?ops ?(1|i)\b"),
    ("waw_x360", r"\bwaw\b|world ?at ?war"),
    ("mw2_tu9", r"mw2|modern ?warfare ?(2|ii)\b"),
    ("ghosts_tu17", r"ghosts|\biw6"),
]

DEFAULT = "bo2_tu18"


def detect_game(names):
    for n in names:
        low = (n or "").lower()
        for mod, pat in GAMES:
            if re.search(pat, low):
                return mod
    return DEFAULT


def profiles():
    return [m for m, _p in GAMES]
