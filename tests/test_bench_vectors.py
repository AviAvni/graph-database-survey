import json
from contextlib import contextmanager

import numpy as np
import pytest

from bench import search, vectors
from bench.asking import Wrong
from bench.graph import SIZES, generate
from bench.reference import Reference
from bench.system import Client, System


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    folder = tmp_path_factory.mktemp("small")
    assert vectors.prepare("small", folder) == json.loads(vectors.CHECKSUMS.read_text())["small"]
    return folder


@pytest.fixture(scope="module")
def people():
    return vectors.directions(vectors.vectors("people", SIZES["small"]))


class Exact(Client):
    """Compares everybody, and forgets the last ones it found if the width is low."""

    def __init__(self, people):
        self.people, self.reference = people, Reference(generate(SIZES["small"]))

    totals = lookup = within = by_city = distance = write_one = write_many = None

    def order(self, vector):
        return (np.argsort(-self.people @ np.array(vector), kind="stable") + 1).tolist()

    def nearest(self, vector, width):
        order = self.order(vector)
        right = min(10, width // 4)
        return order[:right] + order[1000 : 1010 - right]

    def nearest_known(self, vector, width):
        ids = self.nearest(vector, width)
        found = np.unique(self.reference.next(np.array(ids) - 1)) + 1
        return [ids, len(found), int(found.sum())]

    def known_nearest(self, id, vector):
        rings = [r for r, _ in zip(self.reference.rings(id - 1), range(2), strict=False)]
        reached = set((np.concatenate(rings) + 1).tolist())
        return [one for one in self.order(vector) if one in reached][:10]


Exact.__abstractmethods__ = frozenset()


@pytest.fixture
def searches(data, people, monkeypatch):
    monkeypatch.setattr(search, "WARM_UP", 0)
    monkeypatch.setattr(search, "PASSES", 1)

    class Small(System):
        width = 10

        @contextmanager
        def running(self, folder, synced):
            yield

        def connect(self):
            return Exact(people)

        load = disk = None

    Small.__abstractmethods__ = frozenset()
    return search.Searches(data, Small(), lambda: None)


def test_the_search_gets_wider_until_it_finds_enough(searches):
    found = searches.run("nearest_95")
    assert list(found["tries"]) == [10, 15, 20, 30, 40]
    assert found["tries"][10] == pytest.approx(0.2, abs=0.01)
    assert found["width"] == 40 and found["found"] == 1 and len(found["first"]) == 300
    assert found["default"] == {"width": 10, "found": found["tries"][10]}


def test_lists_of_people_are_counted_from_one(searches, monkeypatch):
    monkeypatch.setattr(Exact, "nearest", lambda self, vector, width: self.order(vector)[:10])
    assert searches.run("nearest_95")["width"] == 10
    searches.system.narrowest = 1
    assert searches.run("nearest_95")["width"] == 1


def test_a_wide_default_gives_no_wider_search_than_needed(searches):
    searches.system.width = 200
    found = searches.run("nearest_known_99")
    assert found["width"] == 40 and found["default"] == {"width": 200, "found": 1.0}


def test_both_mixtures_with_relationships_are_right(searches):
    assert searches.run("nearest_known_95")["found"] == 1
    assert "width" not in searches.run("known_nearest")


def test_a_wrong_neighbour_is_found(searches, monkeypatch):
    right = Exact.nearest_known

    def wrong(self, vector, width):
        ids, count, total = right(self, vector, width)
        return [ids, count, total + 1]

    monkeypatch.setattr(Exact, "nearest_known", wrong)
    with pytest.raises(Wrong, match="whom"):
        searches.run("nearest_known_95")


def test_an_index_that_never_finds_enough_has_no_time(searches, monkeypatch):
    monkeypatch.setattr(Exact, "nearest", lambda self, vector, width: list(range(1, 11)))
    with pytest.raises(search.TooFew):
        searches.run("nearest_95")


def test_the_same_person_twice_is_wrong(searches):
    for ids in ([1] * 10, [1, 1], list(range(1, 12))):
        with pytest.raises(Wrong):
            searches.check_people(ids)


def test_people_that_an_index_leaves_out_count_as_not_found(searches, monkeypatch):
    monkeypatch.setattr(Exact, "nearest", lambda self, v, width: self.order(v)[: min(10, width)])
    searches.system.narrowest = 1
    found = searches.run("nearest_95")
    assert found["tries"][8] == pytest.approx(0.8) and found["width"] == 10


def test_no_question_is_repeated_word_for_word(searches, monkeypatch):
    asked, right = [], Exact.nearest

    def remember(self, vector, width):
        asked.append(tuple(vector))
        return right(self, vector, width)

    monkeypatch.setattr(Exact, "nearest", remember)
    assert searches.run("nearest_95")["found"] == 1
    assert len(asked) == len(set(asked)) > 300 * 3
