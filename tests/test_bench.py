import json

import numpy as np
import pytest

from bench.__main__ import CHECKSUMS, prepare
from bench.cases import CLIENTS, REQUESTS, cases
from bench.graph import RELATIONSHIPS_PER_PERSON, SIZES, Graph, generate
from bench.reference import Reference
from bench.workloads import READS, WORKLOADS, WRITES


@pytest.fixture(scope="module")
def small():
    return generate(SIZES["small"])


@pytest.fixture(scope="module")
def small_cases(small):
    return cases(small)


def random_graph(seed: int, people: int = 12, relationships: int = 20) -> Graph:
    """A tiny graph with many loops and dead ends, made without the generator."""
    random = np.random.default_rng(seed)
    chosen = random.choice(people * people, relationships, replace=False)
    source, target = np.divmod(chosen, people)
    other = source != target
    zeros = np.zeros(people, dtype=np.int64)
    return Graph(zeros + 30, zeros, source[other], target[other], zeros[: other.sum()] + 2000)


def paths(graph: Graph, start: int):
    """Every path from one person, as Cypher defines it: no relationship is used twice."""
    edges = list(enumerate(zip(graph.source.tolist(), graph.target.tolist(), strict=True)))

    def extend(at: int, used: frozenset):
        for number, (source, target) in edges:
            if source == at and number not in used:
                yield target, len(used) + 1
                if len(used) < 7:
                    yield from extend(target, used | {number})

    return list(extend(start, frozenset()))


@pytest.mark.parametrize("seed", range(8))
def test_answers_agree_with_listing_every_path(seed):
    graph = random_graph(seed)
    reference = Reference(graph)
    for start in range(graph.people):
        found = paths(graph, start)
        for steps in (1, 2, 3):
            ends = {end + 1 for end, length in found if length <= steps and end != start}
            assert reference.within(start + 1, steps) == [len(ends), sum(ends)]
        for end in set(range(graph.people)) - {start}:
            lengths = [length for reached, length in found if reached == end]
            distance = reference.distance(start + 1, end + 1)
            if lengths:
                assert distance == min(lengths)
            else:
                assert distance is None or distance > 8


def test_no_pair_is_repeated_and_nobody_knows_themselves(small):
    pairs = set(zip(small.source.tolist(), small.target.tolist(), strict=True))
    assert len(pairs) == len(small.source) == small.people * RELATIONSHIPS_PER_PERSON
    assert not (small.source == small.target).any()


def test_a_few_people_have_very_many_relationships(small):
    for end in (small.source, small.target):
        degrees = np.bincount(end, minlength=small.people)
        assert np.median(degrees) < 10 and degrees.max() > 500


@pytest.mark.parametrize("size", ["small", "medium"])
def test_files_and_answers_are_always_the_same(size, tmp_path):
    assert prepare(size, tmp_path) == json.loads(CHECKSUMS.read_text())[size]


def test_the_files_hold_the_graph(small, tmp_path):
    prepare("small", tmp_path)
    people = (tmp_path / "people.csv").read_text().splitlines()
    knows = (tmp_path / "knows.csv").read_text().splitlines()
    assert len(people) == small.people + 1 and len(knows) == len(small.source) + 1
    assert people[1] == f"1,Person 1,{small.age[0]},City {small.city[0]:02}"
    assert knows[-1] == f"{small.source[-1] + 1},{small.target[-1] + 1},{small.since[-1]}"


def test_every_workload_has_cases(small_cases):
    assert set(small_cases) == {workload.id for workload in WORKLOADS}
    assert set(small_cases) == {"load", *READS, *WRITES}
    answers = [answer for _, answer in small_cases["shortest_path"]]
    assert answers.count(None) >= 10 and all(answer != 0 for answer in answers)


def test_ages_are_counted_per_city(small, small_cases):
    ages, cities = small.age.tolist(), small.city.tolist()
    for given, answer in small_cases["aggregate"]:
        expected = {}
        for age, city in zip(ages, cities, strict=True):
            if given["low"] <= age < given["high"]:
                people, total = expected.get(city, (0, 0))
                expected[city] = (people + 1, total + age)
        assert answer == [[f"City {city:02}", *expected[city]] for city in sorted(expected)]


def test_writes_do_not_change_the_answers_of_reads(small, small_cases):
    requests = [request for client in small_cases["mixed"] for request in client]
    assert len(requests) == CLIENTS * REQUESTS
    written = [given["row"] for kind, given, _ in requests if kind == "write_single"]
    written += small_cases["write_single"]
    written += [row for batch in small_cases["write_batch"] for row in batch]
    assert len({row["id"] for row in written}) == len(written)
    # New people only point at original ones, and nobody points at them.
    assert all(row["id"] > small.people >= row["friend"] for row in written)
    share = {kind: sum(r[0] == kind for r in requests) / len(requests) for kind, *_ in requests}
    assert share == pytest.approx({"lookup": 0.4, "steps_1": 0.4, "write_single": 0.2}, abs=0.03)
