"""The points behind the page on which readers make a ranking of their own. A reader says how much
each criterion matters, and the page adds up the points. The survey itself ranks nothing."""

import math
from collections.abc import Callable
from datetime import date

from .models import Checklist, System

ANSWERS = {"yes": 100, "partial": 50, "paid": 50, "no": 0}
SHOWN = {"yes": "Yes", "partial": "Partly", "paid": "Paid", "no": "No", "unknown": "Not known"}
GRAPH = "medium"
SPEED = [
    ("steps_1", "Traversal, 1 step"),
    ("steps_2", "Traversal, 2 steps"),
    ("steps_3", "Traversal, 3 steps"),
    ("lookup", "Lookup"),
    ("aggregate", "Filter and aggregate"),
    ("shortest_path", "Shortest path"),
    ("load", "Bulk load"),
    ("write_single_synced", "Single writes, synced to disk"),
    ("write_batch_synced", "Batched writes, synced to disk"),
    ("mixed_synced", "Mixed reads and writes, synced to disk"),
]
FULL_AGE = 10  # years

Points = tuple[int | None, str]  # None if we do not know, and what the page says about it


def per_ten(value: float, best: float) -> int:
    """100 for the best, 50 for ten times worse, 0 for a hundred times worse or more."""
    return max(0, round(100 - 50 * abs(math.log10(value / best))))


def _feature(system: System, id: str) -> Points:
    entry = system.features.get(id)
    value = entry.value if entry else "unknown"
    return ANSWERS.get(value), SHOWN[value]


def _best(values: dict[str, float], kinds: dict[str, str], lowest: bool) -> dict[str, float]:
    """The best value among the servers, and among the embedded systems."""
    pick = min if lowest else max
    return {
        kind: pick(value for id, value in values.items() if kinds[id] == kind)
        for kind in {kinds[id] for id in values}
    }


def _speed(
    ids: list[str], graph: dict, view: str, measured: dict, show: Callable[[float], str]
) -> dict[str, Points]:
    kinds = {id: about["kind"] for id, about in measured.items()}
    items = {id: graph["items"][id, view] for id in ids if (id, view) in graph["items"]}
    values = {id: item["value"] for id, item in items.items()}
    workload = view.removesuffix("_synced")
    rate = workload == "mixed"
    unit = " requests per second" if rate else " s" if workload == "load" else " ms"
    best = _best(values, kinds, lowest=not rate)
    found = {}
    for id in ids:
        if id in values:
            found[id] = per_ten(values[id], best[kinds[id]]), show(values[id]) + unit
        elif id not in graph["times"]:
            found[id] = None, "Not timed"
        elif (id, view) in graph["unfinished"] or (id, "load") in graph["unfinished"]:
            found[id] = 0, "Did not finish"
        elif view.endswith("_synced") and measured[id]["sync"] == "none":
            found[id] = 0, "Cannot sync every commit"
        else:
            found[id] = 0, "Not supported"
    return found


def _memory(ids: list[str], graph: dict, measured: dict) -> dict[str, Points]:
    kinds = {id: about["kind"] for id, about in measured.items()}
    loads = {id: graph["items"][id, "load"] for id in ids if (id, "load") in graph["items"]}
    values = {id: item["memory"] for id, item in loads.items()}
    best = _best(values, kinds, lowest=True)
    return {
        id: (per_ten(values[id], best[kinds[id]]), f"{values[id] / 1e6:,.0f} MB")
        if id in values
        else (None, "Not timed")
        for id in ids
    }


def criteria(
    checklist: Checklist,
    rows: list[dict],
    by_id: dict[str, System],
    measured: dict,
    graphs: list[dict],
    as_of: date,
    show: Callable[[float], str],
) -> dict:
    """The groups of criteria, and for each system its points and what they rest on."""
    ids = [row["id"] for row in rows]
    groups, points = [], {id: {} for id in ids}

    def add(items: list[tuple[str, str, str, dict[str, Points]]]) -> list[dict]:
        for id, _, _, found in items:
            for system, value in found.items():
                points[system][id] = value
        return [{"id": id, "name": name, "about": about} for id, name, about, _ in items]

    if graph := next((graph for graph in graphs if graph["id"] == GRAPH), None):
        speed = [(view, name, "", _speed(ids, graph, view, measured, show)) for view, name in SPEED]
        memory = _memory(ids, graph, measured)
        speed.append(("memory", "Little memory used", "After loading the graph.", memory))
        groups.append({"name": "Speed", "criteria": add(speed)})

    stars = max(row["stars"] for row in rows)
    people = max(row["contributors"] or 1 for row in rows)
    status = {"Active": 100, "Quiet": 50, "Dormant": 0, "Archived": 0}

    def age(row: dict) -> Points:
        years = (as_of - date.fromisoformat(row["created"])).days / 365.25
        return min(100, round(years / FULL_AGE * 100)), f"{years:.1f} years"

    project = [
        ("open_source", "Open source licence", "Approved by the Open Source Initiative.",
         {r["id"]: (100 if r["open_source"] else 0, r["license"]) for r in rows}),
        ("active", "Active development", "A commit in the last 90 days is 100, in a year 50.",
         {r["id"]: (status[r["status"]], r["status"]) for r in rows}),
        ("stars", "Popularity", "Stars on GitHub.",
         {r["id"]: (per_ten(max(r["stars"], 1), stars), f"{r['stars']:,} stars") for r in rows}),
        ("contributors", "Many contributors", "",
         {r["id"]: (None, "Not known") if r["contributors"] is None
          else (per_ten(max(r["contributors"], 1), people), f"{r['contributors']:,}")
          for r in rows}),
        ("age", "A long history", f"{FULL_AGE} years on GitHub or more is 100.",
         {r["id"]: age(r) for r in rows}),
    ]  # fmt: skip
    groups.append({"name": "Project and licence", "criteria": add(project)})

    for group in checklist.groups:
        features = [
            (f.id, f.name, f.definition, {id: _feature(by_id[id], f.id) for id in ids})
            for f in group.features
            if f.kind == "support"
        ]
        if features:
            groups.append({"name": group.name, "criteria": add(features)})
    return {"groups": groups, "points": points}
