"""What the pages about many clients, vector search and a real network show."""

import math

COUNTS = (1, 4, 16, 64)
KEEPS_ANSWERS = {"nornicdb"}  # by default, and gives them when a question is asked again
WIDTH, HEIGHT, EDGE = 132, 34, 4  # of the small chart of each system


def full_name(question: dict) -> str:
    """The name of a question where its group is not beside it."""
    group, name = question.get("group", ""), question["name"]
    if group.startswith("Exactly"):
        return f"Exactly {name}{', adults' if group.endswith('adults only') else ''}"
    if group.startswith("Up to"):
        return f"Up to {name}"
    if group in ("Adding", "Changing"):
        name = name[0].lower() + name[1:]
        article = (
            "" if name.startswith(("one", "two", "100")) else "an " if name[0] in "aeiou" else "a "
        )
        return f"{group} {article}{name}"
    return name


def crowds(part: dict, measured: dict, rows: list[dict]) -> list[dict]:
    """The rates of every system with each number of clients. Systems whose commits are safe are
    never in one table with systems whose commits are not, and all charts have the same scale."""
    rates = [item["value"] for item in part["items"].values()]
    if not rates:
        return []
    low, high = math.log10(min(rates)), math.log10(max(rates))

    def point(place: int, rate: float) -> str:
        across = EDGE + place * (WIDTH - 2 * EDGE) / (len(COUNTS) - 1)
        up = (math.log10(rate) - low) / ((high - low) or 1)
        return f"{across:.1f},{HEIGHT - EDGE - up * (HEIGHT - 2 * EDGE):.1f}"

    found = []
    for synced, name in ((True, "Every commit synced to disk"), (False, "Commits not synced")):
        groups = []
        for kind, label in (("server", "Servers"), ("embedded", "Embedded")):
            lines = []
            for row in sorted(rows, key=lambda row: row["name"].lower()):
                if row["id"] not in part["times"] or measured[row["id"]]["kind"] != kind:
                    continue
                cells = []
                for count in COUNTS:
                    key = (row["id"], f"clients_{count}_{'synced' if synced else 'not_synced'}")
                    why = part["unfinished"].get(key)
                    cells.append(
                        {
                            "count": count,
                            "item": part["items"].get(key),
                            "limited": part["limited"].get(key),
                            "why": why,
                        }
                    )
                if not any(cell["item"] or cell["limited"] or cell["why"] for cell in cells):
                    continue
                timed = [(place, c["item"]) for place, c in enumerate(cells) if c["item"]]
                best = max((item["value"] for _, item in timed), default=None)
                first = cells[0]["item"]
                lines.append(
                    {
                        "row": row,
                        "cells": cells,
                        "points": [point(place, item["value"]) for place, item in timed],
                        "gain": best / first["value"] if best and first else None,
                    }
                )
            if lines:
                groups.append((label, lines))
        if groups:
            found.append(
                {"id": "synced" if synced else "not-synced", "name": name, "groups": groups}
            )
    return found


def searches(part: dict, rows: list[dict]) -> list[dict]:
    """How widely each index had to search, and what its default finds."""
    found = []
    for row in sorted(rows, key=lambda row: row["name"].lower()):
        items = {level: part["items"].get((row["id"], f"nearest_{level}")) for level in (95, 99)}
        if one := items[95] or items[99]:
            found.append({"row": row, "index": part["times"][row["id"]]["index"], "one": one,
                          "wide": items})  # fmt: skip
    return found


def network(part: dict, measured: dict, rows: list[dict], questions: list[dict]) -> list[dict]:
    """The questions about a real network in groups, each with one column per question. Writes that
    are safe on the disk are in another section than those that are not."""
    sections = []
    for group in dict.fromkeys(one["group"] for one in questions):
        asked = [one for one in questions if one["group"] == group]
        ways = [("", group)]
        if asked[0]["writes"]:
            ways = [("_synced", f"{group}, every commit synced to disk"),
                    ("_not_synced", f"{group}, commits not synced")]  # fmt: skip
        for end, name in ways:
            tables = []
            for kind, label in (("server", "Servers"), ("embedded", "Embedded")):
                lines = []
                for row in sorted(rows, key=lambda row: row["name"].lower()):
                    if row["id"] not in part["times"] or measured[row["id"]]["kind"] != kind:
                        continue
                    cannot = part["times"][row["id"]].get("unsupported", {})
                    keys = [(one["id"], (row["id"], one["id"] + end)) for one in asked]
                    cells = [
                        {
                            "item": part["items"].get(key),
                            "why": part["unfinished"].get(key),
                            "cannot": cannot.get(id),
                            "first": row["id"] in KEEPS_ANSWERS and not asked[0]["writes"],
                        }
                        for id, key in keys
                    ]
                    if any(cell["item"] or cell["why"] for cell in cells):
                        lines.append({"row": row, "cells": cells})
                if lines:
                    tables.append((label, lines))
            if tables:
                id = name.lower().replace(",", "").replace(" ", "-")
                sections.append({"id": id, "name": name, "asked": asked, "tables": tables})
    return sections
