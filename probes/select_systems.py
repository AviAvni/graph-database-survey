"""Prints which systems to probe as a JSON list. Reads the changed files, one per line, from
standard input. Without any, or when the shared code changed, it prints every system."""

import json
import re
import sys
from pathlib import Path

SHARED = {"probes/common.py", "probes/select_systems.py", ".github/workflows/probe.yml"}


def select(changed: list[str], systems: list[str]) -> list[str]:
    if not changed or SHARED & set(changed):
        return systems
    names = (re.fullmatch(r"(?:probes/probe_|systems/)(\w+)\.(?:py|yaml)", c) for c in changed)
    touched = {name[1] for name in names if name}
    return [system for system in systems if system in touched]


if __name__ == "__main__":
    scripts = Path(__file__).parent.glob("probe_*.py")
    known = sorted(script.stem.removeprefix("probe_") for script in scripts)
    print(json.dumps(select(sys.stdin.read().split(), known)))
