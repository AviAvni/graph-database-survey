"""The questions about Pokec. The tests use small random graphs, and not the real network."""

import json
import re

import numpy as np
import pytest

from bench import pokec, record
from bench.asking import Wrong
from bench.pokec_data import CHECKSUMS, SIZES, Chooser, Network, write


def random_network(seed, people=9, friendships=26):
    random = np.random.default_rng(seed)
    source, target = np.divmod(random.choice(people**2, friendships, replace=False), people)
    other = source != target
    return Network(
        random.integers(10, 30, people),
        [f"Place {place}" for place in random.integers(0, 3, people)],
        random.integers(2000, 2012, people),
        source[other],
        target[other],
    )


def trails(network, start):
    """Every path with one to four steps, as Cypher defines it: no friendship is used twice."""
    edges = list(zip(network.source.tolist(), network.target.tolist(), strict=True))

    def extend(path, used):
        for edge in edges:
            if edge[0] == path[-1] and edge not in used:
                yield [*path, edge[1]]
                if len(used) < 3:
                    yield from extend([*path, edge[1]], {*used, edge})

    yield from extend([start], set())


@pytest.mark.parametrize("seed", range(25))
def test_who_is_reached_agrees_with_listing_every_path(seed):
    network = random_network(seed, friendships=10 + 2 * seed)
    everybody = np.ones(network.people, dtype=bool)
    for start in range(network.people):
        found = list(trails(network, start))
        for steps in (1, 2, 3, 4):
            ends = {path[-1] for path in found if len(path) == steps + 1}
            assert set(network.exact(start, steps).tolist()) == ends
            ends = {path[-1] for path in found if len(path) <= steps + 1}
            assert set(network.up_to(start, steps).tolist()) == ends
        for end in set(range(network.people)) - {start}:
            for allowed in (everybody, network.adult):
                fit = [len(p) - 1 for p in found if p[-1] == end and allowed[p].all()]
                steps = network.distance(start, end, allowed)
                assert steps == min(fit) if fit else steps is None or steps > 4


class Answering:
    """A client that finds its answers by listing every path."""

    def __init__(self, network):
        self.network = network
        self.changed = dict.fromkeys(pokec.PROOFS, 0)

    def person(self, place):
        network = self.network
        return [place + 1, f"Person {place + 1}", int(network.age[place]), network.city[place]]

    def pokec(self, id, given):
        network, adult = self.network, self.network.adult
        ages = network.age.tolist()
        if id.startswith("age") or id == "count":
            grown = [age for age in ages if age >= 18]
            return {
                "ages": [[age, ages.count(age)] for age in set(ages)],
                "ages_adults": [[age, grown.count(age)] for age in set(grown)],
                "ages_distinct": [[len(set(ages))]],
                "count": [[len(ages), len(ages)]],
                "age_range": [[min(ages), max(ages), sum(ages) / len(ages)]],
            }[id]
        start = given.get("id", given.get("source")) - 1
        if id.startswith("person"):
            return [self.person(start)]
        found = list(trails(network, start))
        if id.startswith(("exact", "up_to")):
            steps = int(re.search(r"\d", id)[0])
            ends = {
                p[-1] for p in found if len(p) == steps + 1 or "up_to" in id and len(p) <= steps
            }
            ends = [end for end in ends if adult[end] or "adults" not in id]
            return [self.person(end) if "details" in id else [end + 1] for end in ends]
        if id == "any_friend":
            return [self.person(p[1]) for p in found if len(p) == 2][:1]
        if id == "mutual":
            back = [p[1] for p in found if len(p) == 3 and p[2] == start]
            return [[int(network.year[start]), b + 1, int(network.year[b])] for b in back]
        if id == "pattern":
            edges = zip(network.source.tolist(), network.target.tolist(), strict=True)
            fit = [
                one
                for one, other in edges
                for p in found
                if len(p) == 4 and p[3] == other and (one, other) not in zip(p, p[1:], strict=False)
            ]
            return [self.person(one) for one in fit[:1]]
        end = given["target"] - 1
        paths = [p for p in found if p[-1] == end and (adult[p].all() or id != "path_adults")]
        paths = [p for p in paths if len(p) == min(map(len, paths))]
        if id == "all_paths":
            return [[[one + 1 for one in p]] for p in paths if len(p) <= 3]
        return [[[one + 1 for one in p]] for p in paths[:1]]


@pytest.fixture
def asking(tmp_path):
    network = random_network(3, friendships=34)
    write(network, tmp_path)
    return pokec.Asking(tmp_path, None, lambda: None), Answering(network)


@pytest.mark.parametrize("question", pokec.READ, ids=lambda question: question.id)
def test_right_answers_are_accepted_and_wrong_ones_are_not(asking, question):
    asked, client = asking
    assert len(asked.one_pass(client, question.id)) == question.times
    right = client.pokec
    answered = [given for given, _ in asked.cases[question.id] if right(question.id, given)]
    assert answered, "no question has an answer, so this test shows nothing"
    given = answered[0]
    for wrong in (lambda rows: rows[1:], lambda rows: [[10_000, *row[1:]] for row in rows]):

        def answer(id, asked, wrong=wrong):
            return wrong(right(id, asked)) if asked == given else right(id, asked)

        client.pokec = answer
        with pytest.raises((Wrong, ValueError, IndexError, TypeError)):
            asked.one_pass(client, question.id)


@pytest.mark.parametrize("id, none", [("any_friend", False), ("pattern", False), ("path", None)])
def test_no_row_is_right_only_where_there_is_no_answer(asking, id, none):
    asked, client = asking
    given = next(given for given, _ in asked.cases[id] if client.pokec(id, given))
    asked.check_answer(id, given, none, [])
    with pytest.raises(Wrong):
        asked.check_answer(id, given, none, client.pokec(id, given))
    expected = next(expected for other, expected in asked.cases[id] if other == given)
    with pytest.raises(Wrong):
        asked.check_answer(id, given, expected, [])


def test_a_path_that_does_not_exist_or_is_too_long_is_wrong(asking):
    asked, _ = asking
    given = {"source": 1, "target": 3}
    friends = {id: set(asked.links.friends(id)) for id in range(1, 10)}
    via = next(id for id in range(1, 10) if id not in friends[1] or 3 not in friends[id])
    with pytest.raises(Wrong, match="are not friends"):
        asked.check_path("path", given, 2, [[[1, via, 3]]])
    with pytest.raises(Wrong):
        asked.check_path("path", given, 1, [[[1, via, 3]]])


def test_writes_are_counted(asking):
    asked, client = asking
    counts = iter([[5, 100], [205, 100 + asked.cases["add_person"]["changed"][1]], [5, 1], [6, 1]])
    client.pokec_proof = lambda id: next(counts)
    client.pokec = lambda id, given: [[given["id"]]]
    assert len(asked.write(client, "add_person")["first"]) == 200
    with pytest.raises(Wrong):
        asked.write(client, "add_person")


def test_people_are_chosen_by_name():
    pick = Chooser(random_network(1))
    assert pick.people("one", 5) == pick.people("one", 9)[:5] != pick.people("other", 5)


def test_the_report_has_all_questions():
    kept = json.loads((record.DATA / "more_workloads.json").read_text())["pokec"]
    assert [question["id"] for question in kept] == [*pokec.READS, *pokec.WRITES]
    assert len(kept) == 36
    assert set(json.loads(CHECKSUMS.read_text())) <= set(SIZES)


def test_every_two_hops_that_can_be_the_same_friendship_are_compared():
    assert " ".join(pokec.LONG) == " ".join(
        id for id in pokec.CYPHER if pokec.CYPHER[id].count("[:KNOWS]") > 2
    )
    hops = {"exact_3": "012", "exact_4": "0123", "pattern": "0123"}
    for id, numbers in hops.items():
        query = pokec.each_once(id)
        assert [number for number in numbers if f"[r{number}:KNOWS]" in query] == list(numbers)
        assert "[:KNOWS]" not in query and query.count(" WHERE ") == 1
    assert pokec.each_once("exact_3").count("<>") == 1
    assert pokec.each_once("exact_4_adults").count("<>") == 3
    assert "id(r2) <> id(r3)" in pokec.each_once("pattern")
    assert pokec.each_once("exact_4_adults").endswith("AND n.age >= 18 RETURN DISTINCT n.id")
