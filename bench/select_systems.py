"""Prints which systems to measure as a JSON list. Takes names as arguments, or reads the changed
files, one per line, from standard input. A change to shared code means every system."""

import json
import re
import sys
from pathlib import Path

SHARED = r"bench/|\.github/workflows/benchmark\.yml|probes/common\.py"


def select(changed: list[str], systems: list[str]) -> list[str]:
    one = r"(?:bench/systems|data/bench)/([a-z]\w*)\.(?:py|json)"
    touched = [re.fullmatch(one, path) for path in changed]
    shared = [
        path
        for path, name in zip(changed, touched, strict=True)
        if not name and re.match(SHARED, path)
    ]
    names = {name[1] for name in touched if name}
    return systems if shared or not changed else [s for s in systems if s in names]


if __name__ == "__main__":
    known = sorted(path.stem for path in Path(__file__).with_name("systems").glob("[a-z]*.py"))
    if asked := sys.argv[1:]:
        unknown = set(asked) - set(known)
        sys.exit(f"No adapter for {', '.join(sorted(unknown))}") if unknown else None
        print(json.dumps([system for system in known if system in asked]))
    else:
        print(json.dumps(select(sys.stdin.read().split(), known)))
