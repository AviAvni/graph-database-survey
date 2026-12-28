"""Keeps the outcomes for the report: uv run python -m bench.record RESULTS [--check]

RESULTS is a folder with the files that bench/run.py wrote. Writes data/bench/<system>.json, which
says what worked and how the system was set up. The times are kept by bench/times.py. With --check,
nothing is written, and it fails if anything differs."""

import argparse
import json
import sys
from pathlib import Path

from .workloads import WORKLOADS

DATA = Path(__file__).parent.parent / "data"
KEPT = DATA / "bench"
ABOUT = ("name", "version", "kind", "client", "loader", "defaults", "sync", "synced", "note")


def outcome(measured: dict) -> dict:
    kept = {"status": measured["status"]}
    return kept | {"detail": measured["detail"]} if measured.get("detail") else kept


def summary(result: dict) -> dict:
    """What the report needs from one result, with the workloads in their usual order."""
    kept = {key: result["about"][key] for key in ABOUT}
    kept |= {"size": result["size"], "measured": result["started"][:10]}
    kept["outcomes"] = {
        mode: {w.id: outcome(result[mode][w.id]) for w in WORKLOADS if w.id in result[mode]}
        for mode in ("default", "synced")
        if mode in result
    }
    return kept


def questions() -> str:
    """The names and questions of the workloads, for the report."""
    found = [{"id": w.id, "name": w.name, "question": w.question} for w in WORKLOADS]
    return json.dumps(found, indent=1) + "\n"


def comparable(kept: dict) -> dict:
    """Without the date, and without error messages, which can contain times and addresses."""
    same = {key: value for key, value in kept.items() if key != "measured"}
    same["outcomes"] = {
        (mode, workload): found if found["status"] == "unsupported" else found["status"]
        for mode, workloads in kept.get("outcomes", {}).items()
        for workload, found in workloads.items()
    }
    return same


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m bench.record", description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("--check", action="store_true")
    options = parser.parse_args()
    paths = sorted(options.results.rglob("*.json"))
    if not paths:
        sys.exit(f"No results in {options.results}")
    different = []
    for path in paths:
        result = json.loads(path.read_text())
        system = result["system"]
        new, target = summary(result), KEPT / f"{system}.json"
        old = json.loads(target.read_text()) if target.exists() else {}
        before, after = comparable(old), comparable(new)
        if before == after:
            continue
        different.append(system)
        for key in sorted(before.keys() | after.keys()):
            if before.get(key) != after.get(key):
                print(f"{system}, {key}:\n  kept      {old.get(key)}\n  measured  {new.get(key)}")
        if not options.check:
            KEPT.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(new, indent=1, ensure_ascii=False) + "\n")
    if not options.check:
        (DATA / "workloads.json").write_text(questions())
    print(f"{len(paths)} results, {len(different)} different from data/bench")
    if options.check and different:
        sys.exit("Run python -m bench.record on these results and review the changes.")


if __name__ == "__main__":
    main()
