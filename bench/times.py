"""Keeps the times for the report: uv run python -m bench.times RESULTS

RESULTS is a folder with what the machines of one timings run wrote. Every machine ran every
system once, which is called a pass. Writes data/times/<round>/<system>.json with the middle one of
the passes, and the lowest and highest. It refuses results from another processor model, from
machines of different sizes, from fewer than ten passes, or with a wrong answer in them.

A round is the small, medium or large graph, or the parts about many clients or vectors. On the
small graph every workload has to finish. In the other rounds, a workload that did not finish in
every pass is kept with the reason instead of a time."""

import argparse
import json
import sys
from pathlib import Path
from statistics import median, median_low

from . import clients, pokec, search
from .record import DATA, KEPT
from .workloads import WORKLOADS

PROCESSOR = "AMD EPYC 7763 64-Core Processor"  # the same as in .github/workflows/timings.yml
PASSES = 10
TIMES = DATA / "times"
SUITES = {
    "main": [workload.id for workload in WORKLOADS],
    "clients": clients.WORKLOADS,
    "vectors": ["load", *search.WORKLOADS],
    "pokec": ["load", *pokec.READS, *pokec.WRITES],
}
# Our clients were the limit if the database used less of its two processors than this, while the
# whole machine was busier than that.
DATABASE_FREE, MACHINE_FULL = 1.8, 0.9
# These name no person, so one pass asks the same question several times.
ALIKE = [f"pokec_{question.id}" for question in pokec.READ if "$" not in question.cypher]


def numbers(outcome: dict, alike: bool = False) -> dict:
    """What one pass says about one workload. Times of requests are in milliseconds."""
    if "disk" in outcome:
        return {"seconds": outcome["seconds"], "disk": outcome["disk"], "memory": outcome["memory"]}
    if "clients" in outcome:
        about = ("rate", "median", "high", "database_processors", "machine_busy")
        return {key: outcome[key] for key in about if key in outcome}
    if "requests" in outcome:
        return {"rate": outcome["requests"] / outcome["seconds"]}
    passes = outcome.get("later") or [outcome["first"]]
    times = sorted(time for each in passes for time in each)
    found = {"median": times[len(times) // 2], "high": times[len(times) * 99 // 100]}
    if "width" in outcome:
        default = outcome["default"]
        found |= {"width": outcome["width"], "found": outcome["found"]}
        found |= {"default_width": default["width"], "default_found": default["found"]}
    elif outcome.get("later"):  # the same requests, asked for the first time
        found["first"] = outcome["first"][0] if alike else median(outcome["first"])
    return found


def over_passes(found: list[dict]) -> dict:
    """The middle of every number, and the range of the one that the report compares."""
    kept = {key: round(median(each[key] for each in found), 4) for key in found[0]}
    if "width" in kept:  # the passes can differ, because the index is built anew in each
        kept |= {"width": median_low(each["width"] for each in found)}
        kept |= {"found": min(each["found"] for each in found)}
    main = next(iter(found[0]))
    values = [each[main] for each in found]
    return kept | {"from": round(min(values), 4), "to": round(max(values), 4)}


def limited(outcomes: list[dict]) -> int:
    """In how many passes our own clients, and not the database, set the number of requests."""
    return sum(
        outcome.get("database_processors", 2) < DATABASE_FREE
        and outcome.get("machine_busy", 0) > MACHINE_FULL
        for outcome in outcomes
    )


def round_of(result: dict) -> str:
    """The name of the round, which is also the folder of its times."""
    suite = result.get("suite", "main")
    return result["size"] if suite == "main" else suite


def failure(outcomes: list[dict | None]) -> dict | None:
    """Why a workload has no time, and in how many passes. None if it was never reached."""
    bad = [each for each in outcomes if each and each["status"] not in ("ok", "unsupported")]
    if not bad:
        return None
    detail = bad[0].get("detail", "")
    return {"status": bad[0]["status"], "detail": detail, "passes": len(bad)}


def summary(results: list[dict]) -> dict:
    """All passes of one system."""
    name = results[0]["system"]
    if strange := {r["machine"]["processor"] for r in results} - {PROCESSOR}:
        raise ValueError(f"{name} ran on {', '.join(sorted(strange))}")
    sizes = sorted({r["machine"]["cpus"] for r in results})
    if len(sizes) > 1:
        raise ValueError(f"{name} ran on machines with {' and '.join(map(str, sizes))} processors")
    if len({r["run"] for r in results}) < PASSES or len(results) != len(
        {r["run"] for r in results}
    ):
        raise ValueError(f"{name} has {len(results)} results, and {PASSES} passes are needed")
    if len({json.dumps([r["about"], r["size"]], sort_keys=True) for r in results}) > 1:
        raise ValueError(f"The setup of {name} is not the same in every pass")
    kept = {
        "version": results[0]["about"]["version"],
        "size": results[0]["size"],
        "measured": max(r["started"] for r in results)[:10],
        "processor": PROCESSOR,
        "cpus": sizes[0],
        "passes": len(results),
        "times": {},
    }
    if index := results[0]["about"].get("vectors"):
        kept["index"] = index
    suite = results[0].get("suite", "main")
    for mode in ("default", "synced"):
        if "load" not in SUITES[suite]:  # it has no time here, but nothing else runs without it
            loads = [r[mode]["load"] for r in results if "load" in r.get(mode, {})]
            if why := failure(loads):
                kept.setdefault("failed", {}).setdefault(mode, {})["load"] = why
        for workload in SUITES[suite]:
            outcomes = [r.get(mode, {}).get(workload) for r in results]
            statuses = {outcome and outcome["status"] for outcome in outcomes}
            if statuses == {"ok"}:
                found = over_passes([numbers(outcome, workload in ALIKE) for outcome in outcomes])
                if (count := limited(outcomes)) * 2 >= len(outcomes):
                    kept.setdefault("limited", {}).setdefault(mode, {})[workload] = count
                else:
                    kept["times"].setdefault(mode, {})[workload] = found
            elif statuses <= {None}:
                continue
            elif statuses == {"unsupported"}:
                if suite != "main":  # for the others, data/bench/ says why
                    kept.setdefault("unsupported", {})[workload] = outcomes[0]["detail"]
            elif round_of(results[0]) == "small" or "wrong" in statuses:
                raise ValueError(f"{name}, {mode} {workload}: {statuses}")
            elif why := failure(outcomes):
                kept.setdefault("failed", {}).setdefault(mode, {})[workload] = why
    return kept


def other_sizes(kept: dict[str, dict], folder: Path) -> list[str]:
    """Why these times cannot be shown together with the ones that would stay."""
    sizes = {name: times["cpus"] for name, times in kept.items()}
    staying = {p.stem: json.loads(p.read_text())["cpus"] for p in folder.glob("*.json")}
    new = set(sizes.values())
    return [
        f"{name} has times from machines with {cpus} processors, so time every system again"
        for name, cpus in sorted((staying | sizes).items())
        if new and {cpus} != new
    ]


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m bench.times", description=__doc__)
    parser.add_argument("results", type=Path)
    options = parser.parse_args()
    systems: dict[str, list[dict]] = {}
    for path in sorted(options.results.rglob("*.json")):
        result = json.loads(path.read_text())
        systems.setdefault(result["system"], []).append(result)
    refused = []
    found = {}
    for system, results in systems.items():
        try:
            found[system] = summary(results)
        except ValueError as problem:
            refused.append(str(problem))
    rounds = {round_of(result) for results in systems.values() for result in results}
    if len(rounds) != 1:
        sys.exit(f"These are results of {len(rounds)} rounds: {', '.join(sorted(rounds))}")
    folder = TIMES / rounds.pop()
    if mixed := other_sizes(found, folder):
        sys.exit("\n".join(refused + mixed))
    folder.mkdir(parents=True, exist_ok=True)
    for system, kept in found.items():
        (folder / f"{system}.json").write_text(json.dumps(kept, indent=1) + "\n")
    missing = sorted({path.stem for path in KEPT.glob("*.json")} - systems.keys())
    print(f"Kept the times of {len(found)} systems")
    if missing:
        print(f"No results for {', '.join(missing)}, so nothing changed for them")
    if refused:
        sys.exit("\n".join(refused))


if __name__ == "__main__":
    main()
