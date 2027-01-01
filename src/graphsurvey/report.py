"""Builds the report website from the data files. Same data in, same files out."""

import csv
import io
import json
import math
import re
import shutil
from collections import Counter
from datetime import date, timedelta
from itertools import pairwise
from pathlib import Path
from statistics import median

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from . import codemap, editions, ranking
from .collect import SOURCES, WINDOW_DAYS, load_facts, load_history
from .loader import load_yaml
from .models import PICTURES, Checklist, System
from .parts import crowds, full_name, network, searches
from .trends import compare_years, month_name, trend_view, year_spans

MIN_GROWTH_DAYS = 28
MODE_NAMES = {"embedded": "Embedded", "server": "Server", "extension": "Extension"}


def _status(github: dict, as_of: date) -> str:
    if github["archived"]:
        return "Archived"
    idle = (as_of - date.fromisoformat(github["last_commit"])).days
    return "Active" if idle <= 90 else "Quiet" if idle <= 365 else "Dormant"


def _license_name(spdx: str) -> str:
    """Spells out LicenseRef names: SPDX uses them for licences it does not list."""
    return re.sub(r"LicenseRef-(\S+)", lambda match: match[1].replace("-", " "), spdx)


def growth_start(dates: list[str], as_of: date) -> str | None:
    """The date to measure star growth from: 90 days back, or the oldest after 4 weeks."""
    past = sorted(d for d in dates if (as_of - date.fromisoformat(d)).days >= MIN_GROWTH_DAYS)
    full = [d for d in past if (as_of - date.fromisoformat(d)).days >= WINDOW_DAYS]
    return full[-1] if full else past[0] if past else None


def _row(system: System, facts: dict, as_of: date, stars_before: int | None) -> dict:
    github, code = facts["github"], facts["code"]
    issues = github["issues_open"] + github["issues_closed"]
    modes = [MODE_NAMES[mode] for mode in system.run_modes.value]
    lines = code["lines"]
    return {
        "id": system.id,
        "name": system.name,
        "repo": system.repo,
        "affiliation": system.affiliation,
        "modes": f"{system.extends} extension" if system.extends else ", ".join(modes).capitalize(),
        "mode_keys": system.run_modes.value,
        "languages": system.query_languages.value,
        "license": _license_name(system.license.spdx),
        "open_source": system.license.osi_approved,
        "status": _status(github, as_of),
        "stars": github["stars"],
        "stars_gained": None if stars_before is None else github["stars"] - stars_before,
        "forks": github["forks"],
        "contributors": github["contributors"],
        "created": github["created"],
        "last_commit": github["last_commit"],
        "commits_90_days": github["commits_90_days"],
        "commits_year": github["commits_year"],
        "issues": issues,
        "issues_closed_share": github["issues_closed"] / issues if issues else None,
        "version": facts["version"]["version"],
        "released": facts["version"]["released"],
        "commit": code["commit"],
        "product_lines": lines["product"],
        "support_lines": lines["support"],
        "vendored_lines": lines["vendored"],
        "generated_lines": lines["generated"],
        "code_languages": sorted(code["languages"].items(), key=lambda item: (-item[1], item[0])),
        "old": {
            source: facts[source]["as_of"]
            for source in SOURCES
            if facts[source]["as_of"] < str(as_of)
        },
    }


CSV_COLUMNS = (
    "id", "name", "repo", "modes", "languages", "license", "open_source", "status", "stars",
    "stars_gained", "forks", "contributors", "created", "last_commit", "commits_90_days",
    "commits_year", "issues", "issues_closed_share", "version", "released", "product_lines",
    "support_lines", "vendored_lines", "generated_lines",
)  # fmt: skip


def _csv(rows: list[dict]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for row in rows:
        values = (row[column] for column in CSV_COLUMNS)
        writer.writerow(
            "; ".join(v) if isinstance(v, list) else round(v, 4) if isinstance(v, float) else v
            for v in values
        )
    return out.getvalue()


def _features_csv(rows: list[dict], by_id: dict, checklist: Checklist) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(
        ("system", "group", "feature", "value", "note", "source", "checked", "version", "tested")
    )
    for row in sorted(rows, key=lambda row: row["id"]):
        system = by_id[row["id"]]
        found = [
            (group.id, feature.id, system.features.get(feature.id))
            for group in checklist.groups
            for feature in group.features
        ]
        found += [("architecture", name, entry) for name, entry in system.architecture]
        for group, feature, item in found:
            if item:
                value = item.value if isinstance(item.value, str) else "; ".join(item.value)
                about = (item.note, item.evidence, item.checked, item.version)
                tested = "yes" if item.confirmed_by_run else "no"
                writer.writerow((row["id"], group, feature, value, *about, tested))
    return out.getvalue()


TIMINGS_COLUMNS = (
    "graph", "system", "runs_as", "version", "workload", "unit", "first", "time", "lowest",
    "highest", "percentile_99", "passes", "measured", "result", "failed_passes", "reason",
)  # fmt: skip


def _timings_csv(graphs: list[dict], rows: list[dict], measured: dict) -> str:
    """One line per time, and one per workload that has none, with the reason."""
    out = io.StringIO()
    writer = csv.DictWriter(out, TIMINGS_COLUMNS, lineterminator="\n")
    writer.writeheader()
    names = sorted(rows, key=lambda row: row["name"].lower())
    shown = [(graph, view) for graph in graphs for view in graph["shows"]]
    for graph, (workload, synced, unit) in shown:
        view = _view(workload, synced, "")[0]
        for id in (row["id"] for row in names if row["id"] in graph["times"]):
            about = measured[id]
            if not _belongs(about["sync"], synced):
                continue
            kept = graph["times"][id]
            line = {
                "graph": graph["id"],
                "system": id,
                "runs_as": about["kind"],
                "version": kept["version"],
                "workload": view,
                "unit": unit,
                "passes": kept["passes"],
                "measured": kept["measured"],
            }
            cell = about["cells"].get(workload, {})
            if item := graph["items"].get((id, view)):
                line |= {
                    "first": item.get("first"),
                    "time": item["value"],
                    "lowest": item["from"],
                    "highest": item["to"],
                    "percentile_99": item.get("high"),
                    "result": "timed",
                }
            elif why := graph["unfinished"].get((id, view)):
                line |= {"result": "did not finish", "failed_passes": why["passes"]}
                line["reason"] = _reason(why["detail"])
            elif (id, view) in graph["limited"]:
                line |= {
                    "result": "limited by our clients",
                    "reason": "The database had processor time left, and the machine had none.",
                }
            elif workload in kept.get("unsupported", {}):
                line |= {"result": "not supported", "reason": kept["unsupported"][workload]}
            elif cell.get("status") == "unsupported":
                line |= {"result": "not supported", "reason": cell["detail"]}
            elif (id, "load") in graph["unfinished"]:
                line |= {"result": "not reached", "reason": "The graph could not be loaded."}
            else:
                continue
            writer.writerow(line)
    return out.getvalue()


ARCHITECTURE = {
    "storage": "How the graph is stored",
    "engine": "Storage engine",
    "writers": "Two writers at once",
    "execution": "How a query runs",
}


def _long_date(value: str | date | None) -> str:
    if not value:
        return "–"
    day = date.fromisoformat(value) if isinstance(value, str) else value
    return f"{day.day} {day:%b %Y}"


def _number(value: int | None) -> str:
    return "–" if value is None else f"{value:,}"


def _compact(value: int) -> str:
    return f"{value / 1000:,.0f}K" if value >= 1000 else str(value)


class Timeline:
    """Places dates on the shared axis of the lifeline column, in percent."""

    def __init__(self, rows: list[dict], as_of: date):
        first = min(date.fromisoformat(row["created"]) for row in rows)
        self.start, self.end = date(first.year, 1, 1), as_of
        self.years = [y for y in range(first.year, as_of.year + 1) if (as_of.year - y) % 4 == 0]

    def at(self, value: str | date) -> float:
        day = date.fromisoformat(value) if isinstance(value, str) else value
        share = (day - self.start).days / (self.end - self.start).days
        return round(min(max(share, 0), 1) * 100, 2)

    def year(self, year: int) -> float:
        return self.at(date(year, 1, 1))


def count_probed(systems: list[System]) -> dict:
    """How many systems and answers were confirmed by running, and which systems were not run."""
    counts = {s.name: sum(e.confirmed_by_run for e in s.features.values()) for s in systems}
    return {
        "systems": sum(count > 0 for count in counts.values()),
        "answers": sum(counts.values()),
        "missing": sorted((name for name, count in counts.items() if not count), key=str.lower),
    }


OUTCOMES = {
    "ok": "Right",
    "unsupported": "Not supported",
    "wrong": "Wrong",
    "error": "Failed",
    "crash": "Crashed",
    "timeout": "Too slow",
}


def benchmark(root: Path, system: str) -> dict | None:
    """What was measured, with one cell per workload. A problem that appears only when commits are
    synced counts too, because the same question was asked."""
    path = root / "data" / "bench" / f"{system}.json"
    if not path.exists():
        return None
    found = json.loads(path.read_text())
    cells = {}
    for mode, outcomes in found["outcomes"].items():
        for workload, outcome in outcomes.items():
            if workload not in cells or cells[workload]["status"] == "ok":
                only = mode == "synced" and outcome["status"] != "ok"
                cells[workload] = {**outcome, "label": OUTCOMES[outcome["status"]], "synced": only}
    statuses = {cell["status"] for cell in cells.values()}
    return found | {"cells": cells, "right": statuses == {"ok"}, "wrong": "wrong" in statuses}


# What the timings page compares: the workload, whether every commit had to reach the disk, and the
# unit. Systems whose commits are safe are never in one table with systems whose commits are not.
VIEWS = [
    ("load", None, "Seconds"),
    ("lookup", None, "Milliseconds"),
    ("steps_1", None, "Milliseconds"),
    ("steps_2", None, "Milliseconds"),
    ("steps_3", None, "Milliseconds"),
    ("aggregate", None, "Milliseconds"),
    ("shortest_path", None, "Milliseconds"),
    ("write_single", True, "Milliseconds"),
    ("write_single", False, "Milliseconds"),
    ("write_batch", True, "Milliseconds"),
    ("write_batch", False, "Milliseconds"),
    ("mixed", True, "Requests per second"),
    ("mixed", False, "Requests per second"),
]
GRAPHS = [  # the first is on the main timings page
    {"id": "small", "name": "Small graph", "people": 10_000, "page": "timings"},
    {"id": "medium", "name": "Medium graph", "people": 100_000, "page": "timings-medium"},
    {"id": "large", "name": "Large graph", "people": 1_000_000, "page": "timings-large"},
]
CLIENTS = [(f"clients_{count}", True, "Requests per second") for count in (1, 4, 16, 64)]
CLIENTS += [(id, False, unit) for id, _, unit in CLIENTS]
VECTORS = [
    ("load", None, "Seconds"),
    ("nearest_95", None, "Milliseconds"),
    ("nearest_99", None, "Milliseconds"),
    ("nearest_known_95", None, "Milliseconds"),
    ("nearest_known_99", None, "Milliseconds"),
    ("known_nearest", None, "Milliseconds"),
]


def network_views(questions: list[dict]) -> list[tuple]:
    """The same for the questions about a real network."""
    found = [("load", None, "Seconds")]
    for one in questions:
        ways = (True, False) if one["writes"] else (None,)
        found += [(one["id"], synced, "Milliseconds") for synced in ways]
    return found


PARTS = [  # other questions about the medium graph, each with a page of its own
    {"id": "clients", "name": "More clients", "people": 100_000, "page": "timings-clients",
     "shows": CLIENTS},
    {"id": "vectors", "name": "Vector search", "people": 100_000, "page": "timings-vectors",
     "shows": VECTORS},
    {"id": "pokec", "name": "Pokec", "people": 100_000, "page": "timings-pokec"},
]  # fmt: skip
NOTHING_ON_DISK = 10_000  # bytes. An empty folder takes 4,096.
EVEN = 1.1  # the slowest pass may take this much longer than the fastest


def load_times(root: Path, measured: dict, size: str) -> dict:
    """The times of every system that is still described as it was when it was timed."""
    found = {}
    for id, about in measured.items():
        path = root / "data" / "times" / size / f"{id}.json"
        times = json.loads(path.read_text()) if path.exists() else None
        if times and times["version"] == about["version"]:
            found[id] = times
    return found


def _view(id: str, synced: bool | None, name: str) -> tuple[str, str]:
    if synced is None:
        return id, name
    if synced:
        return f"{id}_synced", f"{name}, synced to disk"
    return f"{id}_not_synced", f"{name}, not synced"


def _belongs(sync: str, synced: bool | None) -> bool:
    """Whether a system has a place in a table, going by how it can sync its commits."""
    return synced is None or sync == "option" or synced == (sync == "default")


def view_names(workloads: list[dict]) -> list[tuple[str, str, str]]:
    """The id, name and unit of every table, in order."""
    names = {workload["id"]: workload["name"] for workload in workloads}
    return [(*_view(id, synced, names[id]), unit) for id, synced, unit in VIEWS]


def timing_views(
    rows: list[dict], measured: dict, times: dict, workloads: list[dict], shows: list[tuple] = VIEWS
) -> list:
    """One entry per table pair on the timings page, with positions on a logarithmic axis."""
    by_workload = {workload["id"]: workload for workload in workloads}
    views = []
    for id, synced, unit in shows:
        found = []
        for row in sorted(rows, key=lambda row: row["name"].lower()):
            if row["id"] not in times:
                continue
            sync = measured[row["id"]]["sync"]
            mode = "synced" if synced and sync == "option" else "default"
            kept = times[row["id"]]["times"].get(mode, {})
            time = kept.get(id) if _belongs(sync, synced) else None
            if time:
                value = next(iter(time.values()))
                spread = time["to"] / time["from"]
                found.append({"row": row, "value": value, "spread": spread} | time)
        if not found:
            continue
        ends = [item[key] for item in found for key in ("from", "to", "first") if key in item]
        low = math.floor(math.log10(min(ends)))
        high = max(low + 1, math.ceil(math.log10(max(ends))))

        def at(value: float, low: int = low, high: int = high) -> float:
            return round(3 + 92 * (math.log10(value) - low) / (high - low), 2)

        for item in found:
            item["at"], item["start"], item["end"] = map(
                at, (item["value"], item["from"], item["to"])
            )
            item["at_first"] = at(item["first"]) if "first" in item else None
        view_id, name = _view(id, synced, by_workload[id]["name"])
        views.append(
            {
                "id": view_id,
                "workload": id,
                "name": name,
                "question": by_workload[id]["question"],
                "unit": unit,
                "axis": [
                    (f"{10**n:,g}" if high - low < 5 or (n - low) % 2 == 0 else "", at(10**n))
                    for n in range(low, high + 1)
                ],
                "groups": [
                    (label, [x for x in found if measured[x["row"]["id"]]["kind"] == kind])
                    for label, kind in (("Servers", "server"), ("Embedded", "embedded"))
                ],
            }
        )
    return views


def timed_rounds(
    root: Path, rows: list[dict], measured: dict, workloads: list[dict], rounds: list[dict]
) -> list[dict]:
    """One entry per round that has times, with everything its page shows."""
    names = {workload["id"]: full_name(workload) for workload in workloads}
    found = []
    for graph in rounds:
        times = load_times(root, measured, graph["id"])
        if not times and graph is not GRAPHS[0]:
            continue
        shows = graph.get("shows", VIEWS)
        views = timing_views(rows, measured, times, workloads, shows)
        results = [item for view in views for _, group in view["groups"] for item in group]
        failures, unfinished, limited, unable = {}, {}, {}, {}
        writes = {id for id, synced, _ in shows if synced is not None}
        for id, kept in times.items():
            reasons = [
                why | {"name": names[workload], "synced": mode == "synced"}
                for mode, outcomes in kept.get("failed", {}).items()
                for workload, why in outcomes.items()
            ]
            if reasons:
                failures[id] = reasons
            for workload, why in kept.get("unsupported", {}).items():
                unable.setdefault(id, {}).setdefault(why, []).append(names[workload])
            for mode, outcomes in kept.get("failed", {}).items():
                synced = mode == "synced"
                for workload, why in outcomes.items():
                    if workload in writes:
                        view = _view(workload, synced or measured[id]["sync"] == "default", "")[0]
                    elif synced:
                        continue  # the tables of loads and reads show the defaults
                    else:
                        view = workload
                    unfinished[id, view] = why
            for mode, outcomes in kept.get("limited", {}).items():
                synced = mode == "synced" or measured[id]["sync"] == "default"
                for workload, count in outcomes.items():
                    view, name = _view(workload, synced, names[workload])
                    limited[id, view] = {"name": name, "passes": count}
        items = {
            (item["row"]["id"], view["id"]): item
            for view in views
            for _, group in view["groups"]
            for item in group
        }
        found.append(
            graph
            | {
                "shows": shows,
                "times": times,
                "views": views,
                "items": items,
                "failures": failures,
                "unfinished": unfinished,
                "limited": limited,
                "unable": unable,
                "answering": {id for id, _ in [*items, *limited]},
                "results": len(results),
                "uneven": sum(item["spread"] > EVEN for item in results),
            }
        )
    return found


def findings(systems: list[System], graphs: list[dict]) -> dict:
    """The numbers in the summary on the overview. Its text is in the template."""
    answers = [entry for system in systems for entry in system.features.values()]
    growth = {}
    if len(graphs) > 1:
        small, large = graphs[0]["items"], graphs[1]["items"]
        for workload in ("load", "lookup", "steps_3", "aggregate"):
            both = [key for key in small if key[1] == workload and key in large]
            ratios = [large[key]["value"] / small[key]["value"] for key in both]
            if ratios:
                growth[workload] = {"times": median(ratios), "systems": len(ratios)}
    return {
        "answers": len(answers),
        "unknown": sum(entry.value == "unknown" for entry in answers),
        "values": Counter(
            (id, entry.value)
            for system in systems
            for id, entry in system.features.items()
            if isinstance(entry.value, str)
        ),
        "own_engine": sum(
            bool(system.architecture.engine)
            and system.architecture.engine.value.startswith("Its own")
            for system in systems
        ),
        "growth": growth if len(growth) == 4 else None,
    }


# Messages that say nothing to a reader who does not know the system.
CLEARER = {
    "GraphMemoryExceeded": "Its query service needed more than its share of the memory, which is "
    "1.5 of the 4 GB.",
    "exceeds limit 250000": "It stops a question that needs more than 250,000 rows on the way to "
    "the answer. The server has no setting for this limit.",
}


def _reason(detail: str) -> str:
    """The message in an error, without the names of error classes, codes and the query."""
    for code, text in CLEARER.items():
        if code in detail:
            return text
    if found := re.search(r'"message"\s*:\s*"((?:[^"\\]|\\.)*)"', detail):
        detail = json.loads(f'"{found[1]}"')
    text = detail.strip().split("\n")[0].split("err_msg:")[-1]
    text = re.sub(r"^(\s*[\w:]*(Error|Exception|_error):\s)+", "", text).strip().rstrip(".")
    return text[:1].upper() + text[1:] + "."


def _dedent(code: str) -> str:
    """Moves the lines after the first to the left, as far as they allow."""
    first, *rest = code.rstrip("\n").split("\n")
    extra = min((len(line) - len(line.lstrip()) for line in rest if line.strip()), default=0)
    return "\n".join([first.lstrip(), *(line[max(0, extra - 2) :] for line in rest)])


def _measure(value: float) -> str:
    """Three digits that matter: 1,230 and 12.3 and 0.0123."""
    if value >= 100:
        return f"{value:,.0f}"
    if value < 0.1:
        return f"{value:.3g}"
    return f"{value:.1f}" if value >= 10 else f"{value:.2f}"


def question_names(checklist: Checklist) -> dict[str, str]:
    """What an answer is called, for features and architecture."""
    features = [feature for group in checklist.groups for feature in group.features]
    return {feature.id: feature.name for feature in features} | ARCHITECTURE


def edition_views(state: dict, kept: list[dict], names: dict[str, str]) -> dict:
    """The editions, each with what changed since the one before it, and what changed since."""
    before = {later["id"]: earlier for later, earlier in pairwise(kept)}
    return {
        "editions": [
            one
            | {
                "changes": editions.changes(before[one["id"]], one, names)
                if one["id"] in before
                else None
            }
            for one in kept
        ],
        "since_edition": editions.changes(kept[0], state, names) if kept else None,
    }


def next_edition(as_of: date) -> str:
    return editions.edition_name(f"{as_of + timedelta(days=31 - as_of.day + 1):%Y-%m}")


def build(
    root: Path, checklist: Checklist, systems: list[System], out: Path, edition: str | None = None
) -> list[str]:
    """Writes the site and returns the systems left out because facts are missing. With `edition`,
    every page says that it belongs to that edition and does not change any more."""
    collection = json.loads((root / "data" / "collection.json").read_text())
    as_of = date.fromisoformat(collection["as_of"])
    facts = {system.id: load_facts(root, system.id) for system in systems}
    complete = [s for s in systems if all(source in facts[s.id] for source in SOURCES)]
    missing = [s.name for s in systems if s not in complete]
    history = load_history(root)
    since = growth_start(list(history), as_of)
    before = history.get(since, {})
    rows = sorted(
        (_row(s, facts[s.id], as_of, before.get(s.id)) for s in complete),
        key=lambda r: (-r["stars"], r["id"]),
    )

    trends = {system.id: trend_view(system, facts[system.id], as_of) for system in complete}
    for row in rows:
        row["last_year"] = trends[row["id"]]["years"][0]["commits"]["count"] or 0

    by_id = {system.id: system for system in complete}
    notes = {system.id: system.license.note for system in complete}
    recent = str(as_of - timedelta(days=730))
    measured = {id: found for id in by_id if (found := benchmark(root, id))}
    workloads = json.loads((root / "data" / "workloads.json").read_text())
    more = json.loads((root / "data" / "more_workloads.json").read_text())
    graphs = timed_rounds(root, rows, measured, workloads, GRAPHS)
    parts = [
        found
        for part in PARTS
        for found in timed_rounds(
            root,
            rows,
            measured,
            [*workloads, *more[part["id"]]],
            [{"shows": network_views(more["pokec"])} | part],
        )
    ]
    rounds = [*graphs, *parts]
    times = graphs[0]["times"]
    skipped = json.loads((root / "data" / "skipped.json").read_text())
    files = {id: codemap.read(root / "data" / "code" / f"{id}.csv") for id in by_id}
    code_numbers = {id: found for id in by_id if (found := codemap.numbers(files[id]))}
    state = editions.snapshot(as_of, rows, by_id, rounds)
    kept = [one for one in editions.load(root) if not edition or one["id"] < edition]
    logos = {path.stem for path in (root / "logos").glob("*.png")}
    not_measured = load_yaml(root / "data" / "not_measured.yaml")
    env = Environment(
        loader=FileSystemLoader(root / "templates"),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters.update(
        date=_long_date,
        number=_number,
        compact=_compact,
        month=month_name,
        measure=_measure,
        reason=_reason,
        dedent=_dedent,
    )
    env.globals.update(
        **edition_views(state, kept, question_names(checklist)),
        ranking=ranking.criteria(checklist, rows, by_id, measured, graphs, as_of, _measure),
        rank_graph=ranking.GRAPH,
        edition=edition and editions.edition_name(edition),
        first_edition=next_edition(as_of),
        site=editions.SITE,
        recent=editions.recent_versions(rows, facts, as_of),
        recent_days=editions.RECENT_DAYS,
        recent_since=editions.recent_since(as_of),
        explained=[row for row in rows if by_id[row["id"]].works],
        as_of=as_of,
        rows=rows,
        window=WINDOW_DAYS,
        growth_since=since,
        missing=missing,
        failures=collection["failures"],
        new_count=sum(row["created"] >= recent for row in rows),
        stopped=[row for row in rows if row["status"] in ("Archived", "Dormant")],
        trends=trends,
        years=year_spans(as_of),
        compared=compare_years(list(trends.values())),
        stars_since=min(history, default=None),
        assessed=[by_id[row["id"]] for row in rows if by_id[row["id"]].features],
        by_id=by_id,
        by_name={row["name"]: row for row in rows},
        logos=logos,
        probed=count_probed(systems),
        timeline=Timeline(rows, as_of),
        checklist=checklist,
        architecture=ARCHITECTURE,
        measured=measured,
        code_numbers=code_numbers,
        drawn=[row for row in rows if row["id"] in code_numbers],
        skipped={by_id[id].name: why for id, why in skipped.items() if id not in times},
        not_measured={by_id[id].name: why for id, why in not_measured.items() if id in by_id},
        completed={id for id, found in measured.items() if found["right"]},
        wrong=sum(found["wrong"] for found in measured.values()),
        workloads=workloads,
        times=times,
        nothing_on_disk=NOTHING_ON_DISK,
        in_memory=[
            row
            for row in rows
            if row["id"] in times
            and (stored := by_id[row["id"]].features.get("on_disk"))
            and stored.value != "yes"
        ],
        graphs=graphs,
        rounds=rounds,
        findings=findings(complete, graphs),
        view_names=view_names(workloads),
        even=EVEN,
        licences=sorted(
            ((row, notes[row["id"]]) for row in rows),
            key=lambda pair: (pair[0]["license"].lower(), pair[0]["name"].lower()),
        ),
    )

    if out.exists():
        shutil.rmtree(out)
    (out / "systems").mkdir(parents=True)
    for page in (
        "index",
        "find",
        "compare",
        "rank",
        "popularity",
        "activity",
        "trends",
        "code",
        "maps",
        "licences",
        "features",
        "architecture",
        "works",
        "changes",
        "method",
    ):
        html = env.get_template(f"{page}.html").render(page=page, base="")
        (out / f"{page}.html").write_text(html)
    for graph in graphs:
        html = env.get_template("timings.html").render(page="timings", base="", graph=graph)
        (out / f"{graph['page']}.html").write_text(html)
    for part in parts:
        html = env.get_template(f"{part['page']}.html").render(
            page="timings",
            base="",
            graph=part,
            crowds=crowds(part, measured, rows),
            searches=searches(part, rows),
            sections=network(part, measured, rows, more["pokec"]),
            asked=more["pokec"],
        )
        (out / f"{part['page']}.html").write_text(html)
    for row in rows:
        html = env.get_template("system.html").render(
            page="system",
            base="../",
            row=row,
            system=by_id[row["id"]],
            facts=facts[row["id"]],
            trend=trends[row["id"]],
            sizes=[graph for graph in graphs if row["id"] in graph["times"]],
            others=[part for part in parts if row["id"] in part["times"]],
        )
        (out / "systems" / f"{row['id']}.html").write_text(html)
    for asset in (
        "style.css",
        "table.js",
        "choose.js",
        "rank.js",
        "map.js",
        "works.js",
        "works.css",
        "icon.svg",
        "card.png",
    ):
        shutil.copyfile(root / "templates" / asset, out / asset)
    (out / "code").mkdir()
    for row in rows:
        if own := files[row["id"]]:
            commit = facts[row["id"]]["code"]["commit"]
            text = codemap.script(row["id"], row["name"], row["repo"], commit, own)
            (out / "code" / f"{row['id']}.js").write_text(text)
    (out / "works").mkdir()
    side = env.get_template("works_macros.html").module.side
    for row in rows:
        if works := by_id[row["id"]].works:
            sides = {key: str(side(row, works, key, "")) for key in PICTURES}
            text = json.dumps(sides, ensure_ascii=False)
            script = f"(globalThis.howTheyWork ??= {{}})[{json.dumps(row['id'])}] = {text};\n"
            (out / "works" / f"{row['id']}.js").write_text(script)
    shutil.copytree(root / "templates" / "fonts", out / "fonts")
    (out / "logos").mkdir()
    for id in sorted(logos & by_id.keys()):
        shutil.copyfile(root / "logos" / f"{id}.png", out / "logos" / f"{id}.png")
    (out / "survey.csv").write_text(_csv(rows))
    (out / "features.csv").write_text(_features_csv(rows, by_id, checklist))
    (out / "timings.csv").write_text(_timings_csv(rounds, rows, measured))
    survey = {
        "as_of": str(as_of),
        "systems": [
            {
                **s.model_dump(mode="json"),
                "facts": facts[s.id],
                "benchmark": {
                    k: v for k, v in measured[s.id].items() if k not in ("cells", "right", "wrong")
                }
                if s.id in measured
                else None,
                "times": {
                    graph["id"]: graph["times"][s.id] for graph in rounds if s.id in graph["times"]
                },
            }
            for s in complete
        ],
    }
    (out / "survey.json").write_text(json.dumps(survey, indent=1, ensure_ascii=False) + "\n")
    (out / "edition.json").write_text(json.dumps(state, indent=1, ensure_ascii=False) + "\n")
    return missing
