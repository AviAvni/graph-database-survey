import copy
import json
from datetime import date

import pytest

from graphsurvey.cli import main
from graphsurvey.editions import changes, in_words, is_id, recent_versions

NAMES = {"gql": "GQL"}


def state(**other):
    times = {"version": "1.0", "measured": "2026-12-01", "processor": "P", "cpus": 4}
    lookup = {"name": "Lookup", "unit": "Milliseconds", "value": 1.0, "from": 0.9, "to": 1.1}
    mixed = {"name": "Mixed", "unit": "Requests per second", "value": 100, "from": 95, "to": 105}
    system = {
        "name": "One", "version": "1.0", "released": "2026-12-01", "status": "Active",
        "stars": 10, "license": "MIT", "answers": {"gql": {"value": "no", "version": "1.0"}},
        "times": {"small": times | {"views": {"lookup": lookup, "mixed": mixed}}},
    }  # fmt: skip
    return {"as_of": "2026-12-01", "systems": {"one": system | other}}


def retimed(view, factor, measured="2027-01-01", processor="P"):
    new = copy.deepcopy(state())
    times = new["systems"]["one"]["times"]["small"]
    times |= {"measured": measured, "processor": processor, "version": "1.1"}
    for key in ("value", "from", "to"):
        times["views"][view][key] *= factor
    return new


def test_equal_states_have_no_changes():
    assert not any(changes(state(), state(), NAMES).values())
    assert in_words(changes(state(), state(), NAMES)) == []


def test_versions_licences_and_status_are_compared():
    found = changes(state(), state(version="1.1", license="BUSL-1.1", status="Quiet"), NAMES)
    assert [(x["old"], x["new"]) for x in found["versions"]] == [("1.0", "1.1")]
    assert [(x["old"], x["new"]) for x in found["licences"]] == [("MIT", "BUSL-1.1")]
    assert [(x["old"], x["new"]) for x in found["status"]] == [("Active", "Quiet")]


def test_systems_that_come_and_go_are_named():
    two = {"as_of": "2027-01-01", "systems": {"two": state()["systems"]["one"] | {"name": "Two"}}}
    found = changes(state(), two, NAMES)
    assert [x["name"] for x in found["added"]] == ["Two"]
    assert [x["name"] for x in found["removed"]] == ["One"]


@pytest.mark.parametrize(("version", "because"), [("1.0", None), ("1.1", "1.1")])
def test_an_answer_that_changed_for_the_same_version_is_a_correction(version, because):
    new = state(answers={"gql": {"value": "partial", "version": version}})
    [change] = changes(state(), new, NAMES)["answers"]
    assert (change["name"], change["label"]) == ("One", "GQL")
    assert (change["old"], change["new"], change["version"]) == ("No", "Partial", because)


@pytest.mark.parametrize(
    ("view", "factor", "better", "percent"),
    [("lookup", 0.5, True, 50), ("lookup", 2, False, 100), ("mixed", 2, True, 100)],
)
def test_clear_differences_between_two_rounds_are_told(view, factor, better, percent):
    [change] = changes(state(), retimed(view, factor), NAMES)["times"]
    assert change["name"] == "One"  # the system, not the workload
    assert (change["better"], change["percent"]) == (better, percent)
    assert change["versions"] == ("1.0", "1.1")


@pytest.mark.parametrize(
    "new",
    [
        retimed("lookup", 1.15),  # the passes of the two rounds overlap
        retimed("lookup", 2, measured="2026-12-01"),  # the same round
        retimed("lookup", 2, processor="Q"),
    ],
)
def test_differences_that_may_be_noise_are_not_told(new):
    assert changes(state(), new, NAMES)["times"] == []


def test_only_recent_versions_are_listed():
    rows = [
        {"id": "a", "name": "A", "released": "2026-12-20"},
        {"id": "b", "name": "B", "released": "2026-06-01"},
        {"id": "c", "name": "C", "released": None},
    ]
    releases = {"1": "2026-12-02", "2": "2026-12-20", "0": "2026-06-01"}
    facts = {id: {"trend": {"releases": releases}} for id in "abc"}
    found = recent_versions(rows, facts, date(2026, 12, 28))
    assert [(item["row"]["name"], item["count"]) for item in found] == [("A", 2)]


def test_an_edition_is_named_after_a_month():
    assert is_id("2027-01")
    assert not any(map(is_id, ("2027-13", "27-01", "2027-1", "2027-01-01")))


def run(root, monkeypatch, *arguments):
    monkeypatch.setattr("sys.argv", ["survey", "--root", str(root), *map(str, arguments)])
    return main()


def test_an_edition_is_kept_and_compared(copy_of_survey, monkeypatch):
    root = copy_of_survey
    out, notes = root / "edition", root / "notes.md"
    first = ("edition", "2027-01", "--out", out, "--notes", notes)
    assert run(root, monkeypatch, *first) == 0
    page = (out / "changes.html").read_text()
    assert "This is the January 2027 edition" in page
    assert "noindex" in page
    assert "January 2027" in notes.read_text()
    with pytest.raises(SystemExit, match="may not change"):
        run(root, monkeypatch, *first)

    path = root / "data" / "editions" / "2027-01.json"
    old = json.loads(path.read_text())
    old["systems"]["neo4j"]["version"] = "1.2.3"
    path.write_text(json.dumps(old))
    assert run(root, monkeypatch, "build", "--out", out) == 0
    page = (out / "changes.html").read_text()
    assert "This is the January 2027 edition" not in page
    assert "Since January 2027" in page
    assert "<td>1.2.3</td>" in page
    assert "/editions/2027-01/" in page
