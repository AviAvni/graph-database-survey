"""Collects the facts that CI can measure and stores them in data/facts/."""

import base64
import hashlib
import json
import re
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

from . import code, codemap, sources
from .models import System, VersionSource
from .sources import GitHub, SourceError

WINDOW_DAYS = 90
TREND_MONTHS = 36
SOURCES = ("github", "version", "trend", "code")

REPOSITORY = """
query($owner: String!, $name: String!, $license: String!, $since: GitTimestamp!,
      $yearAgo: GitTimestamp!, $until: GitTimestamp!) {
  repository(owner: $owner, name: $name) {
    nameWithOwner stargazerCount forkCount createdAt isArchived
    open: issues(states: OPEN) { totalCount }
    closed: issues(states: CLOSED) { totalCount }
    license: object(expression: $license) { oid }
    defaultBranchRef { name target { ... on Commit {
      oid committedDate
      recent: history(since: $since, until: $until) { totalCount }
      year: history(since: $yearAgo, until: $until) { totalCount }
    } } }
  }
}"""

TAG = """
query($owner: String!, $name: String!, $tag: String!) {
  repository(owner: $owner, name: $name) { ref(qualifiedName: $tag) { target {
    ... on Commit { committedDate }
    ... on Tag { target { ... on Commit { committedDate } } }
  } } }
}"""


RELEASES = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    refs(refPrefix: "refs/tags/", first: 100, after: $after,
         orderBy: {field: TAG_COMMIT_DATE, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes { name target {
        ... on Commit { committedDate }
        ... on Tag { target { ... on Commit { committedDate } } }
      } }
    }
  }
}"""


def full_months(as_of: date) -> list[date]:
    """First days of the last 36 finished months. The current month is still filling up."""
    last = as_of.year * 12 + as_of.month - 2
    return [date(n // 12, n % 12 + 1, 1) for n in range(last - TREND_MONTHS + 1, last + 1)]


def _tag_date(target: dict | None) -> str | None:
    target = target or {}
    when = target.get("committedDate") or (target.get("target") or {}).get("committedDate")
    return when[:10] if when else None


def latest_version(tags: list[str], source: VersionSource) -> tuple[str, str]:
    """(tag, version) of the highest version among the tags that match."""
    found = [(tag, match["version"]) for tag in tags if (match := re.match(source.pattern, tag))]
    if not found:
        raise SourceError("no tag matches the version pattern")
    return max(found, key=lambda pair: ([int(n) for n in re.findall(r"\d+", pair[1])], pair[0]))


def collect_github(github: GitHub, system: System, as_of: date) -> dict:
    owner, name = system.repo.split("/")
    repo = github.graphql(
        REPOSITORY,
        owner=owner,
        name=name,
        license=f"HEAD:{system.license.file}",
        since=f"{as_of - timedelta(days=WINDOW_DAYS)}T00:00:00Z",
        yearAgo=f"{as_of - timedelta(days=365)}T00:00:00Z",
        until=f"{as_of}T23:59:59Z",
    )["repository"]
    if repo["nameWithOwner"].lower() != system.repo.lower():
        raise SourceError(f"the repository has moved to {repo['nameWithOwner']}")
    commit = repo["defaultBranchRef"]["target"]
    return {
        "stars": repo["stargazerCount"],
        "forks": repo["forkCount"],
        "contributors": github.count(f"/repos/{system.repo}/contributors"),
        "created": repo["createdAt"][:10],
        "archived": repo["isArchived"],
        "issues_open": repo["open"]["totalCount"],
        "issues_closed": repo["closed"]["totalCount"],
        "branch": repo["defaultBranchRef"]["name"],
        "head": commit["oid"],
        "last_commit": commit["committedDate"][:10],
        "commits_90_days": commit["recent"]["totalCount"],
        "commits_year": commit["year"]["totalCount"],
        "license_blob": repo["license"]["oid"] if repo["license"] else None,
    }


def _version_in_file(github: GitHub, source: VersionSource) -> str:
    file, _ = github.request("GET", f"/repos/{source.repo}/contents/{source.path}")
    text = base64.b64decode(file["content"]).decode()
    match = re.search(source.pattern, text, re.MULTILINE)
    if not match:
        raise SourceError(f"no line of {source.path} matches the version pattern")
    return match["version"]


def collect_version(github: GitHub, system: System, as_of: date) -> dict:
    if system.version_source.type == "commit":
        return {"version": None, "tag": None, "released": None}
    if system.version_source.type == "file":
        version = _version_in_file(github, system.version_source)
        return {"version": version, "tag": None, "released": None}
    tag, version = latest_version(sources.tags(system.repo), system.version_source)
    owner, name = system.repo.split("/")
    ref = github.graphql(TAG, owner=owner, name=name, tag=f"refs/tags/{tag}")["repository"]["ref"]
    return {"version": version, "tag": tag, "released": _tag_date((ref or {}).get("target"))}


def _releases(github: GitHub, system: System, since: str) -> dict[str, str]:
    """Release dates by version. A version tagged several times keeps its first date."""
    owner, name = system.repo.split("/")
    found: dict[str, str] = {}
    after = None
    while True:
        refs = github.graphql(RELEASES, owner=owner, name=name, after=after)["repository"]["refs"]
        for node in refs["nodes"]:
            when = _tag_date(node["target"])
            match = re.match(system.version_source.pattern, node["name"])
            if when and match and when >= since:
                version = match["version"]
                found[version] = min(when, found.get(version, when))
        dates = [when for node in refs["nodes"] if (when := _tag_date(node["target"]))]
        if not refs["pageInfo"]["hasNextPage"] or (dates and dates[-1] < since):
            return found
        after = refs["pageInfo"]["endCursor"]


def collect_trend(github: GitHub, system: System, as_of: date) -> dict:
    months = full_months(as_of)
    ends = [*months[1:], as_of.replace(day=1)]
    parts = " ".join(
        f'm{i}: history(since: "{start}T00:00:00Z",'
        f' until: "{end - timedelta(days=1)}T23:59:59Z") {{ totalCount }}'
        for i, (start, end) in enumerate(zip(months, ends, strict=True))
    )
    query = (
        "query($owner: String!, $name: String!) { repository(owner: $owner, name: $name)"
        f" {{ defaultBranchRef {{ target {{ ... on Commit {{ {parts} }} }} }} }} }}"
    )
    owner, name = system.repo.split("/")
    counts = github.graphql(query, owner=owner, name=name)["repository"]["defaultBranchRef"]
    tagged = system.version_source.type == "tag"
    return {
        "commits": {
            f"{month:%Y-%m}": counts["target"][f"m{i}"]["totalCount"]
            for i, month in enumerate(months)
        },
        "releases": _releases(github, system, str(months[0])) if tagged else {},
    }


def collect_code(github: GitHub, system: System, as_of: date) -> dict:
    with tempfile.TemporaryDirectory(prefix="survey-") as folder:
        repo = Path(folder) / "repo"
        commit = sources.clone(system.repo, repo)
        files = code.list_files(repo, system.code)
        commits = sources.commits_by_file(repo, as_of - timedelta(days=WINDOW_DAYS))
    own = codemap.own_files(files, system.code, commits)
    return {
        "commit": commit,
        "tool": f"scc {code.SCC_VERSION}",
        **code.count(files, system.code),
        "changed_files": sum(file["commits"] > 0 for file in own),
        "files": own,
    }


COLLECTORS: dict[str, Callable[[GitHub, System, date], dict]] = {
    "github": collect_github,
    "version": collect_version,
    "trend": collect_trend,
    "code": collect_code,
}


def _code_rules_id(system: System) -> str:
    """Changes whenever the counting rules change, so old counts are not reused."""
    source = Path(code.__file__).read_bytes() + system.code.model_dump_json().encode()
    return hashlib.sha256(source).hexdigest()[:12]


def _collect_system(
    github: GitHub, system: System, previous: dict, as_of: date, wanted: tuple[str, ...]
) -> tuple[dict, list[dict]]:
    facts = dict(previous)
    failures = []
    head = None
    for source in wanted:
        try:
            if source == "code":
                rules = _code_rules_id(system)
                old = previous.get("code", {})
                same = head and old.get("commit") == head and old.get("rules") == rules
                # Without new commits, the 90 days still move on and leave old ones behind.
                if same and not old.get("changed_files"):
                    facts["code"] = {**old, "as_of": str(as_of)}
                    continue
                result = {**collect_code(github, system, as_of), "rules": rules}
            else:
                result = COLLECTORS[source](github, system, as_of)
            facts[source] = {"as_of": str(as_of), **result}
            if source == "github":
                head = result["head"]
        except Exception as error:  # one bad source must never stop the others
            message = str(error) if isinstance(error, SourceError) else repr(error)
            failures.append({"system": system.id, "source": source, "error": message})
    return facts, failures


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def load_facts(root: Path, system_id: str) -> dict:
    path = root / "data" / "facts" / f"{system_id}.json"
    return json.loads(path.read_text()) if path.exists() else {}


def load_history(root: Path) -> dict[str, dict[str, int]]:
    """Star counts by date, then by system."""
    path = root / "data" / "stars.csv"
    history: dict[str, dict[str, int]] = {}
    if path.exists():
        for line in path.read_text().splitlines()[1:]:
            when, system_id, stars = line.split(",")
            history.setdefault(when, {})[system_id] = int(stars)
    return history


def _record_stars(root: Path, facts: dict[str, dict], as_of: date) -> None:
    """Adds today's star counts. Growth is measured from this file.

    GitHub only shows the dates of stars to people with access to a repository, so using them
    would favour projects the survey's maintainer works on.
    """
    history = load_history(root)
    for system_id, known in facts.items():
        if known.get("github", {}).get("as_of") == str(as_of):
            history.setdefault(str(as_of), {})[system_id] = known["github"]["stars"]
    lines = [
        f"{when},{system_id},{stars}"
        for when, counts in sorted(history.items())
        for system_id, stars in sorted(counts.items())
    ]
    (root / "data" / "stars.csv").write_text("\n".join(["date,system,stars", *lines]) + "\n")


def collect(
    root: Path,
    systems: list[System],
    github: GitHub,
    as_of: date,
    wanted: tuple[str, ...] = SOURCES,
    workers: int = 6,
) -> list[dict]:
    """Updates every facts file and returns what failed. Failed sources keep their old values."""
    if "code" in wanted and code.tool_version() != code.SCC_VERSION:
        raise SystemExit(f"scc {code.SCC_VERSION} is needed, found {code.tool_version()}")
    with ThreadPoolExecutor(workers) as pool:
        results = list(
            pool.map(
                lambda s: _collect_system(github, s, load_facts(root, s.id), as_of, wanted),
                systems,
            )
        )
    failures = []
    both = list(zip(systems, results, strict=True))
    for system, (facts, failed) in both:
        # The files are many, so they have a table of their own.
        if own := facts.get("code", {}).pop("files", None):
            codemap.write(root / "data" / "code" / f"{system.id}.csv", own)
        write_json(root / "data" / "facts" / f"{system.id}.json", facts)
        failures += failed
    if "github" in wanted:
        _record_stars(root, {system.id: facts for system, (facts, _) in both}, as_of)
    write_json(root / "data" / "collection.json", {"as_of": str(as_of), "failures": failures})
    return failures
