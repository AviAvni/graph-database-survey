from base64 import b64encode
from datetime import date
from urllib.error import HTTPError

import pytest
from test_collect import system  # noqa: F401 (fixture)

from graphsurvey.models import FeatureEntry
from graphsurvey.pages import Pages
from graphsurvey.sources import SourceError
from graphsurvey.stale import find_reasons, issue_body, sync_issues

AS_OF = date(2026, 12, 27)
FACTS = {
    "github": {"as_of": "2026-12-27", "license_blob": "a" * 40},
    "version": {"as_of": "2026-12-27", "version": "2.19.0"},
}


def entry(version="2.19.0", checked="2026-12-01"):
    return FeatureEntry(
        value="yes",
        version=version,
        checked=checked,
        evidence="https://example.org/acid#top",
        quote="Transactions are fully ACID.",
    )


PAGE = "<html><script>var x</script><p>Transactions are <b>fully</b>\n ACID.</p></html>"


class Answers:
    """Stands in for the network: maps an address to its page or to an error."""

    def __init__(self, monkeypatch, **pages):
        def get(url):
            answer = pages.get(url.rsplit("/", 1)[1], PAGE)
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr("graphsurvey.pages._get", get)


def http_error(code):
    return HTTPError("https://example.org", code, "", {}, None)


@pytest.fixture(autouse=True)
def network(monkeypatch):
    monkeypatch.setattr("graphsurvey.pages.SECOND_LOOK", 0, raising=False)
    return Answers(monkeypatch)


def reasons(system, facts=FACTS, **features):  # noqa: F811
    system = system.model_copy(update={"features": features})
    return find_reasons(system, facts, AS_OF, Pages(None))


def test_fresh_data_needs_nothing(system):  # noqa: F811
    assert reasons(system, acid=entry()) == []


def test_patch_release_is_ignored_and_minor_release_is_not(system):  # noqa: F811
    assert reasons(system, acid=entry("2.19.4")) == []
    assert reasons(system, acid=entry("2.18.6"), rdf=entry("2.18.6"), gql=entry()) == [
        "Version 2.19.0 is out. Checked against 2.18.6: acid, rdf."
    ]


@pytest.mark.parametrize(
    ("facts", "text"),
    [
        ({"github": {"license_blob": "b" * 40}}, "changed since it was reviewed"),
        ({"github": {"license_blob": None}}, "no longer exists"),
        ({"code": {"as_of": "2026-11-01"}}, "lines of code could not be collected since"),
    ],
)
def test_changed_facts_are_noticed(system, facts, text):  # noqa: F811
    found = reasons(system, facts)
    assert len(found) == 1 and text in found[0]


def test_old_checks_and_dead_links_are_noticed(system, monkeypatch):  # noqa: F811
    Answers(monkeypatch, acid=http_error(404))
    found = reasons(system, acid=entry(checked="2026-06-01"))
    assert found == [
        "Last checked more than 180 days ago: acid.",
        "This source is gone: https://example.org/acid#top",
    ]


def test_a_passage_that_left_its_page_is_noticed(system, monkeypatch):  # noqa: F811
    Answers(monkeypatch, acid="<html><p>Transactions are no longer supported.</p></html>")
    assert reasons(system, acid=entry(), rdf=entry()) == [
        "The quoted passage is no longer on https://example.org/acid#top: acid, rdf."
    ]


@pytest.mark.parametrize("answer", [http_error(403), http_error(500), TimeoutError()])
def test_a_page_that_cannot_be_read_is_not_reported(system, monkeypatch, answer):  # noqa: F811
    Answers(monkeypatch, acid=answer)
    assert reasons(system, acid=entry()) == []


def test_a_page_that_is_missing_only_once_is_not_reported(system, monkeypatch):  # noqa: F811
    seen = set()

    def get(url):
        if url not in seen:
            seen.add(url)
            raise http_error(404)
        return PAGE

    monkeypatch.setattr("graphsurvey.pages._get", get)
    assert reasons(system, acid=entry()) == []


def test_readme_and_release_passages_are_read_through_the_api(monkeypatch):
    class Api:
        def request(self, method, path):
            if path == "/repos/a/b/readme":
                return {"content": b64encode(b"It is **fast** and [safe](x).").decode()}, {}
            if path == "/repos/a/b/releases/tags/v1":
                return {"body": None, "assets": [{"name": "demo-linux-x64.tar.gz"}]}, {}
            raise SourceError("not found", 404)

    pages = Pages(Api())
    assert not pages.lacks("https://github.com/a/b#about", "fast and safe")
    assert not pages.lacks("https://github.com/a/b/releases/tag/v1", "linux-x64")
    assert pages.lacks("https://github.com/a/b/releases/tag/v1", "windows-x64")
    assert pages.is_gone("https://github.com/a/b/releases/tag/v2")
    assert not Pages(None).lacks("https://github.com/a/b", "not looked at without a token")


class FakeIssues:
    def __init__(self):
        self.issues, self.writes = [], 0

    def request(self, method, path, body=None):
        if method == "GET":
            return [dict(i) for i in self.issues if i["state"] == "open"], {}
        self.writes += 1
        if method == "POST":
            self.issues.append({"number": len(self.issues) + 1, "state": "open", **body})
            return self.issues[-1], {}
        issue = self.issues[int(path.rsplit("/", 1)[1]) - 1]
        issue.update(body)
        return issue, {}


def test_one_issue_is_opened_updated_and_closed(system):  # noqa: F811
    github = FakeIssues()

    def sync(*found):
        return sync_issues(github, "me/survey", [system], {"demo": list(found)} if found else {})

    assert sync() == []
    assert sync("A") == ["opened #1 for demo"]
    assert sync("A") == [] and github.writes == 1
    assert sync("A", "B") == ["updated #1 for demo"]
    assert github.issues[0]["body"] == issue_body(system, ["A", "B"])
    assert sync() == ["closed #1 for demo"]
    assert sync("C") == ["opened #2 for demo"]


def test_duplicate_issues_are_closed(system):  # noqa: F811
    github = FakeIssues()
    for _ in range(2):
        body = issue_body(system, ["A"])
        github.request("POST", "/issues", {"title": "x", "body": body, "labels": []})
    changes = sync_issues(github, "me/survey", [system], {"demo": ["A"]})
    assert changes == ["closed duplicate #2 for demo"]
    assert [i["state"] for i in github.issues] == ["open", "closed"]


def test_a_file_under_a_tag_with_a_slash_is_found(monkeypatch):
    raw = "https://raw.githubusercontent.com/apache/age/refs/tags/PG18/v1.8.0-rc0/README.md"

    def get(url):
        if url != raw:
            raise http_error(404)
        return "The passage"

    monkeypatch.setattr("graphsurvey.pages._get", get)
    monkeypatch.setattr("graphsurvey.pages.SECOND_LOOK", 0)
    url = "https://github.com/apache/age/blob/PG18/v1.8.0-rc0/README.md"
    pages = Pages(None)
    assert not pages.is_gone(url)
    assert not pages.lacks(url, "The passage") and pages.lacks(url, "Something else")
    assert pages.is_gone(url.replace("README", "GONE"))
