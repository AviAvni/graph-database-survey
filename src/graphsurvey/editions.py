"""Dated editions, and what changed between them. An edition is a small file with what the report
said on that day. Comparing two of them gives the list of changes, so nobody writes it by hand."""

import json
import re
from datetime import date, timedelta
from pathlib import Path

from .models import System

RECENT_DAYS = 30
CLEAR = 1.1  # a time has to differ by more than this, and the ranges may not overlap
SITE = "https://aviavni.github.io/graph-database-survey"


def edition_name(id: str) -> str:
    return f"{date.fromisoformat(id + '-01'):%B %Y}"


def snapshot(as_of: date, rows: list[dict], by_id: dict[str, System], graphs: list[dict]) -> dict:
    """What the report says now, as far as changes in it are worth telling."""
    systems = {}
    for row in sorted(rows, key=lambda row: row["id"]):
        system = by_id[row["id"]]
        entries = {**system.features, **dict(system.architecture)}
        systems[row["id"]] = {
            "name": row["name"],
            "version": row["version"],
            "released": row["released"],
            "status": row["status"],
            "stars": row["stars"],
            "license": row["license"],
            "answers": {
                id: {"value": entry.value, "version": entry.version}
                for id, entry in entries.items()
                if entry
            },
            "times": {},
        }
    for graph in graphs:
        views = {view["id"]: view for view in graph["views"]}
        for (id, view), item in graph["items"].items():
            kept = graph["times"][id]
            about = {key: kept.get(key) for key in ("version", "measured", "processor", "cpus")}
            times = systems[id]["times"].setdefault(graph["id"], about | {"views": {}})
            times["views"][view] = {
                "name": views[view]["name"],
                "unit": views[view]["unit"],
                **{key: item[key] for key in ("value", "from", "to")},
            }
    return {"as_of": str(as_of), "systems": systems}


def load(root: Path) -> list[dict]:
    """All editions, the latest first."""
    paths = sorted((root / "data" / "editions").glob("*.json"), reverse=True)
    return [
        {"id": path.stem, "name": edition_name(path.stem), **json.loads(path.read_text())}
        for path in paths
    ]


def _shown(value: str | list[str]) -> str:
    """An answer the way the report shows it."""
    if isinstance(value, list):
        return ", ".join(value) or "None"
    return value.replace("_", " ")[:1].upper() + value.replace("_", " ")[1:]


def _time_changes(old: dict, new: dict) -> list[dict]:
    """Differences that two rounds of the same benchmark show clearly."""
    found = []
    for graph, now in new.items():
        before = old.get(graph)
        if not before or before["measured"] == now["measured"]:
            continue
        if any(before[key] != now[key] for key in ("processor", "cpus")):
            continue
        for view, item in now["views"].items():
            was = before["views"].get(view)
            if not was or (item["from"] <= was["to"] and was["from"] <= item["to"]):
                continue
            ratio = item["value"] / was["value"]
            if max(ratio, 1 / ratio) <= CLEAR:
                continue
            more_is_better = item["unit"] == "Requests per second"
            found.append(
                {
                    "graph": graph,
                    "view": view,
                    "label": item["name"],
                    "unit": item["unit"],
                    "old": was["value"],
                    "new": item["value"],
                    "versions": (before["version"], now["version"]),
                    "percent": round(abs(ratio - 1) * 100),
                    "more": ratio > 1,
                    "better": (ratio > 1) == more_is_better,
                }
            )
    return found


def changes(old: dict, new: dict, names: dict[str, str]) -> dict[str, list[dict]]:
    """What differs, by kind. `names` has the name of every feature and architecture question."""
    found = {
        kind: []
        for kind in ("added", "removed", "versions", "times", "answers", "licences", "status")
    }
    before, now = old["systems"], new["systems"]
    order = sorted(before.keys() | now.keys(), key=lambda id: (now.get(id) or before[id])["name"])
    for id in sorted(order, key=lambda id: (now.get(id) or before[id])["name"].lower()):
        if id not in before or id not in now:
            found["added" if id in now else "removed"].append(
                {"id": id, "name": (now.get(id) or before[id])["name"]}
            )
            continue
        was, item = before[id], now[id]
        about = {"id": id, "name": item["name"]}
        if was["version"] != item["version"] and item["version"]:
            change = {"old": was["version"], "new": item["version"], "released": item["released"]}
            found["versions"].append(about | change)
        for kind, key in (("licences", "license"), ("status", "status")):
            if was[key] != item[key]:
                found[kind].append(about | {"old": was[key], "new": item[key]})
        for question, answer in item["answers"].items():
            earlier = was["answers"].get(question)
            if not earlier or earlier["value"] == answer["value"]:
                continue
            # The same version cannot have changed, so the earlier answer was wrong or missing.
            corrected = earlier["version"] == answer["version"]
            found["answers"].append(
                about
                | {
                    "question": question,
                    "label": names.get(question, question),
                    "old": _shown(earlier["value"]),
                    "new": _shown(answer["value"]),
                    "version": None if corrected else answer["version"],
                }
            )
        found["times"] += [about | change for change in _time_changes(was["times"], item["times"])]
    return found


def recent_since(as_of: date) -> str:
    return str(as_of - timedelta(days=RECENT_DAYS))


def recent_versions(rows: list[dict], facts: dict[str, dict], as_of: date) -> list[dict]:
    """The systems with a new version in the last 30 days, the latest first."""
    since = recent_since(as_of)
    found = []
    for row in rows:
        dates = [day for day in facts[row["id"]]["trend"]["releases"].values() if day >= since]
        if row["released"] and row["released"] >= since:
            found.append({"row": row, "count": max(len(dates), 1)})
    found.sort(key=lambda item: item["row"]["name"].lower())
    return sorted(found, key=lambda item: item["row"]["released"], reverse=True)


def in_words(found: dict[str, list[dict]]) -> list[str]:
    """One line per kind of change, for the notes of a release on GitHub."""
    labels = {
        "added": "New in the survey",
        "removed": "No longer in the survey",
        "versions": "New versions",
        "licences": "Licence changed",
        "status": "Activity changed",
    }
    lines = []
    for kind, label in labels.items():
        if items := found[kind]:
            told = [f"{x['name']} {x['new']}" if "new" in x else x["name"] for x in items]
            lines.append(f"- **{label}:** {', '.join(told)}")
    if items := found["answers"]:
        corrected = sum(not item["version"] for item in items)
        lines.append(f"- **Answers:** {len(items)} changed, {corrected} of them corrections")
    if items := found["times"]:
        faster = sum(item["better"] for item in items)
        lines.append(f"- **Times:** {faster} clearly better, {len(items) - faster} clearly worse")
    return lines


def notes(id: str, state: dict, earlier: list[dict], names: dict[str, str]) -> str:
    """The text of the release on GitHub."""
    lines = [
        f"What the [graph database survey]({SITE}/) said in {edition_name(id)}, about "
        f"{len(state['systems'])} systems. The numbers were collected on {state['as_of']}.",
        "",
        f"- [Read this edition]({SITE}/editions/{id}/). It does not change any more.",
        "- The files below have its data.",
        "",
    ]
    if earlier:
        told = in_words(changes(earlier[0], state, names)) or ["Nothing."]
        lines += [f"## What changed since {earlier[0]['name']}", "", *told, ""]
    lines.append("The maintainer of this survey works on FalkorDB, one of the systems compared.")
    return "\n".join(lines) + "\n"


def is_id(text: str) -> bool:
    return bool(re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", text))
