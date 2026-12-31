import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from graphsurvey.ranking import _memory, _speed, per_ten
from graphsurvey.report import build
from graphsurvey.validate import load_survey

SCRIPT = Path(__file__).parent.parent / "templates" / "rank.js"
MEASURED = {
    "fast": {"kind": "server", "sync": "default"},
    "slow": {"kind": "server", "sync": "none"},
    "inside": {"kind": "embedded", "sync": "default"},
    "stuck": {"kind": "server", "sync": "default"},
}


def graph(view, **values):
    items = {(id, view): {"value": value, "memory": value} for id, value in values.items()}
    return {"items": items, "times": dict.fromkeys(MEASURED, {}), "unfinished": {}}


def test_points_fall_by_half_for_each_ten_times():
    found = [per_ten(value, 2) for value in (2, 20, 200, 20_000)]
    assert found == [100, 50, 0, 0]
    assert per_ten(10, 100) == 50  # more is better


def test_servers_and_embedded_systems_are_not_compared_by_speed():
    times = graph("steps_1", fast=1.0, slow=10.0, inside=0.001)
    times["unfinished"]["stuck", "steps_1"] = {}
    found = _speed([*MEASURED, "other"], times, "steps_1", MEASURED, str)
    assert found["fast"] == (100, "1.0 ms")
    assert found["slow"] == (50, "10.0 ms")
    assert found["inside"][0] == 100
    assert found["stuck"] == (0, "Did not finish")
    assert found["other"] == (None, "Not timed")


def test_more_requests_are_better_and_less_memory_is():
    found = _speed(
        ["fast", "slow"], graph("mixed_synced", fast=1000), "mixed_synced", MEASURED, str
    )
    assert found == {
        "fast": (100, "1000 requests per second"),
        "slow": (0, "Cannot sync every commit"),
    }
    found = _memory(["fast", "slow", "other"], graph("load", fast=1e9, slow=1e8), MEASURED)
    assert found == {
        "fast": (50, "1,000 MB"),
        "slow": (100, "100 MB"),
        "other": (None, "Not timed"),
    }


@pytest.fixture
def points(copy_of_survey):
    checklist, systems, _ = load_survey(copy_of_survey)
    build(copy_of_survey, checklist, systems, copy_of_survey / "site")
    page = (copy_of_survey / "site" / "rank.html").read_text()
    found = json.loads(re.search(r'id="points">(.*?)</script>', page, re.S)[1])
    return page, found, {system.id: system for system in systems}


def test_the_page_has_points_for_every_choice_and_chooses_nothing(points):
    page, found, systems = points
    choices = re.findall(r'<input type="radio" name="(\w+)" value="0" checked', page)
    assert len(choices) == page.count("<fieldset") > 40
    assert not re.search(r'value="[123]" checked', page)
    assert found.keys() == systems.keys()
    for id, own in found.items():
        assert own.keys() == set(choices), id
        assert all(value is None or 0 <= value <= 100 for value, _ in own.values()), id


def test_an_unknown_answer_is_not_a_no(points):
    _, found, systems = points
    seen = set()
    for id, own in found.items():
        for feature, entry in systems[id].features.items():
            if feature in own:
                expected = {"yes": 100, "partial": 50, "paid": 50, "no": 0, "unknown": None}
                assert own[feature][0] == expected[entry.value], (id, feature)
                seen.add(entry.value)
    assert {"yes", "no", "unknown"} <= seen


@pytest.mark.skipif(not shutil.which("node"), reason="Node is not installed")
def test_the_ranking_is_the_weighted_average():
    points = {
        "a": {"x": [100, ""], "y": [0, ""]},
        "b": {"x": [50, ""], "y": [None, ""]},
        "c": {"x": [100, ""], "y": [0, ""]},
        "d": {"x": [0, ""], "y": [100, ""]},
    }
    code = SCRIPT.read_text() + (
        f"console.log(JSON.stringify([ranking.rank({json.dumps(points)}, {{x: 3, y: 1}}),"
        f" ranking.rank({json.dumps(points)}, {{x: 0}})]))"
    )
    done = subprocess.run(["node", "-e", code], capture_output=True, text=True, check=True)
    found, nothing = json.loads(done.stdout)
    assert [(x["id"], x["place"], x["score"], x["most"]) for x in found] == [
        ("a", 1, 75, 75),
        ("c", 1, 75, 75),
        ("b", 3, 37.5, 62.5),
        ("d", 4, 25, 25),
    ]
    assert {x["score"] for x in nothing} == {0}


def test_age_counts_up_to_ten_years(points):
    _, found, _ = points
    assert max(own["age"][0] for own in found.values()) == 100
