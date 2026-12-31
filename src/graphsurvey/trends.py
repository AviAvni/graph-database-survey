"""Turns monthly commit counts and release dates into the charts of the Trends page."""

from datetime import date

from .collect import full_months
from .models import System

YEAR = 12


def month_name(month: str) -> str:
    return f"{date.fromisoformat(month + '-01'):%b %Y}"


def _plural(count: int, noun: str) -> str:
    return f"{count:,} {noun}{'' if count == 1 else 's'}"


def _sum(months: list[str], counts: dict[str, int], since: str) -> dict:
    """A total over the months from `since` on. None if there are none, or one is missing."""
    own = [month for month in months if month >= since]
    known = bool(own) and all(month in counts for month in own)
    return {
        "count": sum(counts[month] for month in own) if known else None,
        "partial": known and since > months[0],
    }


def year_spans(as_of: date) -> list[dict[str, str]]:
    """The three 12-month spans before the current month, latest first."""
    months = [f"{month:%Y-%m}" for month in full_months(as_of)]
    starts = range(len(months) - YEAR, -1, -YEAR)
    return [{"start": months[i], "end": months[i + YEAR - 1]} for i in starts]


def trend_view(system: System, facts: dict, as_of: date) -> dict:
    trend = facts["trend"]
    commits = trend["commits"]
    months = [f"{month:%Y-%m}" for month in full_months(as_of)]
    created = facts["github"]["created"][:7]
    own_from = system.history.own_commits_from
    own_since = max(created, f"{own_from:%Y-%m}") if own_from else created

    # After an outage the newest months can be missing. They are unknown, not zero.
    # A project without version tags has an unknown number of releases, not none.
    tagged = system.version_source.type == "tag"
    releases = {month: 0 for month in months if tagged and month in commits}
    for released in trend["releases"].values():
        if released[:7] in releases:
            releases[released[:7]] += 1

    known = {month: commits[month] for month in months if month in commits}
    largest = max(known.values(), default=0)
    first = min((month for month, count in known.items() if count), default=created)
    cells = []
    for month in months:
        count, released = known.get(month), releases.get(month, 0)
        classes = []
        if month >= min(first, created):
            classes.append("own" if month >= own_since else "other")
        if released:
            classes.append("release" if month >= created else "release before")
        text = f"{month_name(month)}: "
        if count is None:
            classes, text = ["unknown"], text + "not collected"
        elif month < min(first, created):
            text += "not started"
        else:
            text += _plural(count, "commit")
            text += f", {_plural(released, 'release')}" if released else ""
        height = round(max(count / largest * 100, 2), 1) if count else 0
        cells.append({"classes": " ".join(classes), "text": text, "height": height})

    own = {month: count for month, count in known.items() if month >= own_since}
    if any(own.values()):
        busiest = max(own, key=own.get)  # the first one, if several are equal
        summary = f"Busiest month: {month_name(busiest)}, {_plural(own[busiest], 'commit')}"
    elif created > months[-1]:
        summary = f"Started in {month_name(created)}. The chart has only whole months"
    else:
        summary = "No commits in these three years"
    before = any(count for month, count in known.items() if month < own_since)
    spans = [months[i : i + YEAR] for i in range(len(months) - YEAR, -1, -YEAR)]
    return {
        "cells": cells,
        "summary": summary,
        "note": system.history.note
        or ("Gray months are older than this GitHub repository." if before else None),
        "labels": [
            (month[:4], round(i / len(months) * 100, 2))
            for i, month in enumerate(months)
            if month.endswith("-01")
        ],
        "years": [
            {"commits": _sum(span, known, own_since), "releases": _sum(span, releases, created)}
            for span in spans
        ],
    }


def compare_years(views: list[dict]) -> dict[str, int]:
    """How many projects made more commits in the last year than in the one before."""
    pairs = []
    for view in views:
        last, before = (view["years"][i]["commits"] for i in (0, 1))
        if None not in (last["count"], before["count"]) and not before["partial"]:
            pairs.append(last["count"] > before["count"])
    return {"more": sum(pairs), "total": len(pairs)}
