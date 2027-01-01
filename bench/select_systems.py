"""Prints which systems to measure as a JSON list. Takes names as arguments, or reads the changed
files, one per line, from standard input. A change to shared code means every system, except the
slow ones in data/skipped.json. Those run if they are asked for, or if their own file changed."""

import json
import re
import sys
from collections.abc import Iterable
from pathlib import Path

SKIPPED = Path(__file__).parent.parent / "data" / "skipped.json"
# These work on results or adapters, or are about parts that the report does not show yet.
ASIDE = (
    r"bench/(?:newer|steady|times|clients|search|vectors|vector_checksums|"
    r"pokec|pokec_data|pokec_checksums)\.(?:py|json)"
)
SHARED = rf"(?!{ASIDE})bench/|\.github/workflows/benchmark\.yml|probes/common\.py"


def select(changed: list[str], systems: list[str], skipped: Iterable[str]) -> list[str]:
    one = r"(?:bench/systems|data/bench)/([a-z]\w*)\.(?:py|json)"
    touched = [re.fullmatch(one, path) for path in changed]
    shared = [
        path
        for path, name in zip(changed, touched, strict=True)
        if not name and re.match(SHARED, path)
    ]
    names = {name[1] for name in touched if name}
    if shared or not changed:
        names |= set(systems) - set(skipped)
    return [system for system in systems if system in names]


if __name__ == "__main__":
    known = sorted(path.stem for path in Path(__file__).with_name("systems").glob("[a-z]*.py"))
    if asked := sys.argv[1:]:
        unknown = set(asked) - set(known)
        sys.exit(f"No adapter for {', '.join(sorted(unknown))}") if unknown else None
        print(json.dumps([system for system in known if system in asked]))
    else:
        print(json.dumps(select(sys.stdin.read().split(), known, json.loads(SKIPPED.read_text()))))
