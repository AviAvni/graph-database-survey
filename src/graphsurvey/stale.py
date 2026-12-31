"""Finds judged data that may be out of date and keeps one GitHub issue per system."""

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date

from .models import System
from .pages import Pages
from .sources import GitHub

MAX_AGE_DAYS = 180
MAX_FACT_AGE_DAYS = 21
LABEL = "stale-data"
CLOSED = {"state": "closed", "state_reason": "completed"}
SOURCE_NAMES = {
    "github": "GitHub figures",
    "version": "version",
    "trend": "commit and release history",
    "code": "lines of code",
}


def _release(version: str) -> tuple[int, ...]:
    """Major and minor number: patch releases rarely change features."""
    return tuple(int(n) for n in re.findall(r"\d+", version)[:2])


def find_reasons(system: System, facts: dict, as_of: date, pages: Pages) -> list[str]:
    reasons = []
    blob = facts.get("github", {}).get("license_blob", system.license.reviewed_blob)
    if blob is None:
        reasons.append(f"The licence file `{system.license.file}` no longer exists.")
    elif blob != system.license.reviewed_blob:
        reasons.append(f"The licence file `{system.license.file}` changed since it was reviewed.")

    current = facts.get("version", {}).get("version")
    behind: dict[str, list[str]] = {}
    for name, entry in system.judged.items():
        if current and entry.version and _release(entry.version) < _release(current):
            behind.setdefault(entry.version, []).append(name)
    for version, names in sorted(behind.items()):
        reasons.append(
            f"Version {current} is out. Checked against {version}: {', '.join(sorted(names))}."
        )

    if system.works and current and _release(system.works.version) < _release(current):
        reasons.append(
            f"Version {current} is out. How it works was read in {system.works.version}."
        )

    checks = {
        "how it runs": system.run_modes.checked,
        "query languages": system.query_languages.checked,
        "licence": system.license.checked,
        **{name: entry.checked for name, entry in system.judged.items()},
    }
    old = sorted(name for name, when in checks.items() if (as_of - when).days > MAX_AGE_DAYS)
    if old:
        reasons.append(f"Last checked more than {MAX_AGE_DAYS} days ago: {', '.join(old)}.")

    links = {system.run_modes.evidence, system.query_languages.evidence}
    links |= {entry.evidence for entry in system.judged.values() if entry.evidence}
    gone = {url for url in sorted(links) if pages.is_gone(url)}
    reasons += [f"This source is gone: {url}" for url in sorted(gone)]
    changed: dict[str, list[str]] = {}
    for name, entry in system.judged.items():
        if entry.quote and entry.evidence not in gone and pages.lacks(entry.evidence, entry.quote):
            changed.setdefault(entry.evidence, []).append(name)
    for url, names in sorted(changed.items()):
        reasons.append(f"The quoted passage is no longer on {url}: {', '.join(sorted(names))}.")

    for source, name in SOURCE_NAMES.items():
        when = facts.get(source, {}).get("as_of")
        if when and (as_of - date.fromisoformat(when)).days > MAX_FACT_AGE_DAYS:
            reasons.append(f"The {name} could not be collected since {when}.")
    return reasons


def find_all(
    systems: list[System], facts: dict[str, dict], as_of: date, pages: Pages
) -> dict[str, list[str]]:
    with ThreadPoolExecutor(8) as pool:
        found = pool.map(lambda s: find_reasons(s, facts[s.id], as_of, pages), systems)
        return {s.id: reasons for s, reasons in zip(systems, found, strict=True) if reasons}


def _marker(system_id: str) -> str:
    return f"<!-- graphsurvey:{system_id} -->"


def issue_body(system: System, reasons: list[str]) -> str:
    lines = [
        _marker(system.id),
        f"The data for [{system.name}](https://github.com/{system.repo}) may be out of date:",
        "",
        *[f"- {reason}" for reason in reasons],
        "",
        f"Check the sources and update `systems/{system.id}.yaml` in a pull request. "
        "[How to edit the data](../blob/main/docs/DATA.md)",
        "",
        "CI updates this issue every week and closes it once nothing is out of date.",
    ]
    return "\n".join(lines)


def sync_issues(
    github: GitHub, repo: str, systems: list[System], stale: dict[str, list[str]]
) -> list[str]:
    """Opens, updates and closes issues. Returns a line for each change."""
    issues, page = [], 1
    while True:
        path = f"/repos/{repo}/issues?state=open&labels={LABEL}&per_page=100&page={page}"
        batch, _ = github.request("GET", path)
        issues += batch
        if len(batch) < 100:
            break
        page += 1

    changes = []
    for system in systems:
        matching = [i for i in issues if _marker(system.id) in (i["body"] or "")]
        matching.sort(key=lambda i: i["number"])
        issue = matching[0] if matching else None
        reasons = stale.get(system.id)
        # GitHub's list lags by some seconds, so two quick runs can open an issue twice.
        for extra in matching[1:]:
            github.request("PATCH", f"/repos/{repo}/issues/{extra['number']}", CLOSED)
            changes.append(f"closed duplicate #{extra['number']} for {system.id}")
        if reasons:
            body = issue_body(system, reasons)
            if issue is None:
                title = f"{system.name}: data may be out of date"
                new = {"title": title, "body": body, "labels": [LABEL]}
                created, _ = github.request("POST", f"/repos/{repo}/issues", new)
                changes.append(f"opened #{created['number']} for {system.id}")
            elif (issue["body"] or "").replace("\r\n", "\n") != body:
                github.request("PATCH", f"/repos/{repo}/issues/{issue['number']}", {"body": body})
                changes.append(f"updated #{issue['number']} for {system.id}")
        elif issue is not None:
            github.request("PATCH", f"/repos/{repo}/issues/{issue['number']}", CLOSED)
            changes.append(f"closed #{issue['number']} for {system.id}")
    return changes
