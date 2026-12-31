"""What the pages about many clients and about vector search show."""

import math

COUNTS = (1, 4, 16, 64)
WIDTH, HEIGHT, EDGE = 132, 34, 4  # of the small chart of each system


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
