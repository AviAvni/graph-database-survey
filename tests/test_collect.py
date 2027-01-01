import base64
import json
import re
from datetime import date

import pytest

from graphsurvey import code, collect, sources
from graphsurvey.models import CodeRules, System, VersionSource
from graphsurvey.sources import SourceError

AS_OF = date(2026, 12, 27)


@pytest.fixture
def system():
    checked = {"checked": "2026-12-01", "evidence": "https://example.org/docs"}
    return System.model_validate(
        {
            "id": "demo",
            "name": "Demo",
            "repo": "acme/demo",
            "run_modes": {"value": ["embedded"], **checked},
            "query_languages": {"value": ["Cypher"], **checked},
            "license": {
                "spdx": "MIT",
                "osi_approved": True,
                "file": "LICENSE",
                "reviewed_blob": "a" * 40,
                "checked": "2026-12-01",
            },
            "version_source": {"type": "tag", "pattern": r"^v(?P<version>\d+\.\d+\.\d+)$"},
        }
    )


class FakeGitHub:
    """Answers like GitHub for one repository. `broken` makes every call fail."""

    pages = {None: {"pageInfo": {"hasNextPage": False}, "nodes": []}}

    def __init__(self, stars=1, broken=False, name="acme/demo"):
        self.stars, self.broken, self.name = stars, broken, name

    def _check(self):
        if self.broken:
            raise SourceError("GitHub answered 502")

    def graphql(self, query, **variables):
        self._check()
        if query == collect.RELEASES:
            return {"repository": {"refs": self.pages[variables["after"]]}}
        if "m35:" in query:
            months = {f"m{i}": {"totalCount": i} for i in range(36)}
            return {"repository": {"defaultBranchRef": {"target": months}}}
        if "tag" in variables:
            target = {"target": {"committedDate": "2026-12-05T10:00:00Z"}}
            return {"repository": {"ref": {"target": target}}}
        commit = {
            "oid": "c" * 40,
            "committedDate": "2026-12-20T10:00:00Z",
            "recent": {"totalCount": 5},
            "year": {"totalCount": 50},
        }
        return {
            "repository": {
                "nameWithOwner": self.name,
                "stargazerCount": self.stars,
                "forkCount": 3,
                "createdAt": "2025-01-01T00:00:00Z",
                "isArchived": False,
                "open": {"totalCount": 1},
                "closed": {"totalCount": 9},
                "license": {"oid": "a" * 40},
                "defaultBranchRef": {"name": "main", "target": commit},
            }
        }

    def count(self, path):
        self._check()
        return 7


FILES = [
    code.SourceFile("src/main.rs", "Rust", 100, comments=20, branches=5),
    code.SourceFile("tests/a.rs", "Rust", 40),
]

CHANGED: dict[str, int] = {}


@pytest.fixture
def offline(monkeypatch):
    """Replaces git and the line counter, and counts how often code is cloned."""
    clones = []
    monkeypatch.setattr(sources, "tags", lambda repo: ["v1.2.0", "v1.10.0", "nightly"])
    monkeypatch.setattr(sources, "clone", lambda repo, folder: clones.append(repo) or "c" * 40)
    monkeypatch.setattr(sources, "commits_by_file", lambda folder, since: CHANGED)
    monkeypatch.setattr(code, "list_files", lambda folder, rules: FILES)
    monkeypatch.setattr(code, "tool_version", lambda: code.SCC_VERSION)
    return clones


def files_in(root):
    return {path.name: path.read_text() for path in (root / "data").rglob("*.json")}


def test_same_inputs_give_identical_files(tmp_path, system, offline):
    github = FakeGitHub()
    for name in ("one", "two"):
        assert collect.collect(tmp_path / name, [system], github, AS_OF) == []
    assert files_in(tmp_path / "one") == files_in(tmp_path / "two")


def test_version_from_a_file(tmp_path, system, offline):
    where = {
        "repo": "host/registry",
        "path": "demo.yml",
        "pattern": r"^  version: (?P<version>.+)$",
    }
    source = VersionSource(type="file", **where)
    system = system.model_copy(update={"version_source": source})

    class WithFile(FakeGitHub):
        text = "extension:\n  version: 1.0.0\n  language: C++\n"

        def request(self, method, path):
            assert (method, path) == ("GET", "/repos/host/registry/contents/demo.yml")
            return {"content": base64.encodebytes(self.text.encode()).decode()}, {}

    assert collect.collect(tmp_path, [system], WithFile(), AS_OF) == []
    facts = collect.load_facts(tmp_path, "demo")
    assert facts["version"]["version"] == "1.0.0"
    assert facts["version"]["released"] is None
    assert facts["trend"]["releases"] == {}

    WithFile.text = "nothing here"
    failures = collect.collect(tmp_path, [system], WithFile(), AS_OF)
    assert [f["error"] for f in failures] == ["no line of demo.yml matches the version pattern"]
    assert collect.load_facts(tmp_path, "demo") == facts


def test_outage_keeps_old_values_with_their_real_date(tmp_path, system, offline, monkeypatch):
    collect.collect(tmp_path, [system], FakeGitHub(), AS_OF)
    before = collect.load_facts(tmp_path, "demo")

    def no_git(*args):
        raise SourceError("git clone: could not resolve host")

    monkeypatch.setattr(sources, "tags", no_git)
    monkeypatch.setattr(sources, "clone", no_git)
    later = date(2027, 1, 3)
    failures = collect.collect(tmp_path, [system], FakeGitHub(broken=True), later)

    assert collect.load_facts(tmp_path, "demo") == before
    assert {f["source"] for f in failures} == set(collect.SOURCES)
    recorded = json.loads((tmp_path / "data" / "collection.json").read_text())
    assert recorded == {"as_of": "2027-01-03", "failures": failures}


def test_one_broken_source_does_not_stop_the_others(tmp_path, system, offline, monkeypatch):
    monkeypatch.setattr(sources, "tags", lambda repo: ["nightly"])
    failures = collect.collect(tmp_path, [system], FakeGitHub(), AS_OF)
    assert failures == [
        {"system": "demo", "source": "version", "error": "no tag matches the version pattern"}
    ]
    assert set(collect.load_facts(tmp_path, "demo")) == {"github", "trend", "code"}


def test_code_is_cloned_again_only_when_needed(tmp_path, system, offline):
    collect.collect(tmp_path, [system], FakeGitHub(), AS_OF)
    collect.collect(tmp_path, [system], FakeGitHub(), date(2027, 1, 3))
    assert len(offline) == 1
    assert collect.load_facts(tmp_path, "demo")["code"]["as_of"] == "2027-01-03"
    changed = system.model_copy(update={"code": CodeRules(vendored=["src/"])})
    collect.collect(tmp_path, [changed], FakeGitHub(), date(2027, 1, 10))
    assert len(offline) == 2


def test_recent_commits_are_counted_again_while_there_are_any(tmp_path, system, offline):
    CHANGED["src/main.rs"] = 3
    try:
        collect.collect(tmp_path, [system], FakeGitHub(), AS_OF)
    finally:
        CHANGED.clear()  # three months later
    table = tmp_path / "data" / "code" / "demo.csv"
    header = "path,language,lines,comments,branches,commits\n"
    assert table.read_text() == header + "src/main.rs,Rust,100,20,5,3\n"
    assert "files" not in collect.load_facts(tmp_path, "demo")["code"]
    collect.collect(tmp_path, [system], FakeGitHub(), date(2027, 3, 28))
    assert table.read_text() == header + "src/main.rs,Rust,100,20,5,0\n"
    collect.collect(tmp_path, [system], FakeGitHub(), date(2027, 4, 4))
    assert len(offline) == 2


def test_moved_repository_is_reported(tmp_path, system, offline):
    failures = collect.collect(tmp_path, [system], FakeGitHub(name="other/demo"), AS_OF)
    assert failures[0]["error"] == "the repository has moved to other/demo"


@pytest.mark.parametrize(
    ("as_of", "first", "last"),
    [
        (AS_OF, "2023-12-01", "2026-11-01"),
        (date(2027, 1, 1), "2024-01-01", "2026-12-01"),
        (date(2026, 11, 30), "2023-11-01", "2026-10-01"),
    ],
)
def test_only_full_months_are_counted(as_of, first, last):
    months = collect.full_months(as_of)
    assert (len(months), str(months[0]), str(months[-1])) == (36, first, last)


def test_releases_are_read_until_they_are_too_old(system):
    def page(after, *tags):
        nodes = [{"name": n, "target": {"committedDate": f"{d}T10:00:00Z"}} for n, d in tags]
        return {"pageInfo": {"hasNextPage": True, "endCursor": after}, "nodes": nodes}

    github = FakeGitHub()
    # The third page is missing on purpose: asking for it would fail.
    github.pages = {
        None: page("two", ("v1.1.0", "2026-12-05"), ("nightly", "2026-12-04")),
        "two": page("three", ("v1.0.0", "2023-12-01"), ("v0.9.0", "2023-11-30")),
    }
    trend = collect.collect_trend(github, system, AS_OF)
    assert trend["releases"] == {"1.1.0": "2026-12-05", "1.0.0": "2023-12-01"}
    assert list(trend["commits"].items())[::35] == [("2023-12", 0), ("2026-11", 35)]


def test_star_counts_are_kept_by_date(tmp_path, system, offline):
    for day, stars in ((date(2026, 12, 20), 5), (AS_OF, 8), (AS_OF, 9)):
        collect.collect(tmp_path, [system], FakeGitHub(stars), day)
    collect.collect(tmp_path, [system], FakeGitHub(broken=True), date(2027, 1, 3))
    assert collect.load_history(tmp_path) == {"2026-12-20": {"demo": 5}, "2026-12-27": {"demo": 9}}


@pytest.mark.parametrize(
    ("pattern", "tags", "expected"),
    [
        # Numbers, not text: 1.10 is newer than 1.9.
        (r"^v(?P<version>\d+\.\d+\.\d+)$", ["v1.9.0", "v1.10.0"], "1.10.0"),
        # Neo4j: calendar versions beside older tags and other products.
        (
            r"^(?P<version>20\d\d\.\d\d\.\d+)$",
            ["browser-0.1.24", "5.26.1", "3.2.0-alpha08", "2026.11.0", "2026.02.3"],
            "2026.11.0",
        ),
        # Relate: extension packages are tagged in the same repository.
        (
            r"^v(?P<version>\d+\.\d+\.\d+)$",
            ["relate-extensions-storage-codec-structured-0.1.0", "v1.7.0"],
            "1.7.0",
        ),
        # Release candidates are skipped.
        (r"^v(?P<version>\d+\.\d+\.\d+)$", ["v3.15.0-rc2", "v3.14.0"], "3.14.0"),
        # Apache AGE: one tag per PostgreSQL version.
        (
            r"^PG\d+/v(?P<version>\d+\.\d+\.\d+)-rc\d+$",
            ["v1.1.0-rc0", "PG17/v1.7.0-rc0", "PG18/v1.8.0-rc0"],
            "1.8.0",
        ),
    ],
)
def test_latest_version(pattern, tags, expected):
    source = VersionSource(type="tag", pattern=pattern)
    assert collect.latest_version(tags, source)[1] == expected


@pytest.mark.parametrize(
    ("path", "category"),
    [
        ("src/storage/table.rs", "product"),
        ("src/latest/table.rs", "product"),
        ("third_party/antlr/lexer.cpp", "vendored"),
        ("3rdParty/boost/test/a.cpp", "vendored"),
        ("deps/tests/a.c", "vendored"),
        ("crates/omnigraph-bench/src/lib.rs", "support"),
        ("community/kernel/src/test/java/A.java", "support"),
        ("engine/src/GraphTest.java", "support"),
        ("worker/draft_test.go", "support"),
        ("proofs/btree/Main.lean", "support"),
        ("protos/pb/pb.pb.go", "generated"),
        ("mine/deps/a.c", "product"),
        ("copied/list.rs", "vendored"),
    ],
)
def test_code_categories(path, category):
    rules = CodeRules(product=["mine/"], vendored=["*/list.rs"])
    assert code.categorize(path, rules) == category


def test_generated_marks_are_exact():
    assert code.GENERATED_MARK.search(b"// Generated from LcypherParser.g4 by ANTLR 4.13")
    assert code.GENERATED_MARK.search(b"/* automatically generated by rust-bindgen 0.70 */")
    assert not code.GENERATED_MARK.search(b"//! Auto-generated submodule, see engine/mod.rs")


def test_only_reads_are_retried(monkeypatch):
    calls = []

    def fail(request, timeout):
        calls.append(request.get_method())
        raise sources.urllib.error.URLError("offline")

    monkeypatch.setattr(sources.urllib.request, "urlopen", fail)
    github = sources.GitHub("token", pause=0)
    for method, tries in (("GET", 3), ("POST", 1)):
        calls.clear()
        with pytest.raises(SourceError, match=re.escape("could not be reached")):
            github.request(method, "/x", {} if method == "POST" else None)
        assert calls == [method] * tries
