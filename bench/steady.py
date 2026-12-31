"""Says whether GitHub's machines are as fast as when the published times were taken.

python3 -m bench.steady RESULTS SYSTEM   compares new results of a system that has not changed

New versions are timed later than the systems they are compared with. If a system that is still the
same got faster or slower, the machines have changed, and every system has to be timed again."""

import argparse
import json
import sys
from pathlib import Path
from statistics import median

from .times import TIMES, summary

ALLOWED = 0.1  # the same as for an even result


def ratios(new: dict, old: dict) -> dict[str, float]:
    """New time over old time. For requests per second it is the other way round, so more than 1
    is always slower."""
    found = {}
    for mode, workloads in new["times"].items():
        for workload, now in workloads.items():
            before = old["times"].get(mode, {}).get(workload)
            if not before:
                continue
            main = next(iter(now))
            ratio = now[main] / before[main]
            found[f"{mode} {workload}"] = 1 / ratio if main == "rate" else ratio
    return found


def verdict(found: dict[str, float]) -> tuple[bool, str]:
    middle = median(found.values())
    steady = 1 / (1 + ALLOWED) <= middle <= 1 + ALLOWED
    change = f"{abs(middle - 1):.0%} {'slower' if middle > 1 else 'faster'}"
    return steady, f"half of its {len(found)} times are at least {change} than the published ones"


def main() -> None:
    parser = argparse.ArgumentParser(prog="python3 -m bench.steady", description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("system")
    options = parser.parse_args()
    by_size: dict[str, list[dict]] = {}
    for path in sorted(options.results.rglob(f"{options.system}-*.json")):
        result = json.loads(path.read_text())
        by_size.setdefault(result["size"], []).append(result)
    if not by_size:
        sys.exit(f"No results of {options.system} in {options.results}")
    bad = False
    for size, results in by_size.items():
        old = json.loads((TIMES / size / f"{options.system}.json").read_text())
        steady, said = verdict(ratios(summary(results), old))
        bad |= not steady
        print(f"{options.system} on the {size} graph: {said}")
    if bad:
        sys.exit("The machines are not as fast as they were. Time every system again.")


if __name__ == "__main__":
    main()
