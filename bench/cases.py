"""Chooses the parameters of the workloads and works out the right answers."""

import numpy as np

from .graph import AGES, CITIES, YEARS, Graph, city_name, crowded, draw, spread
from .reference import Reference

LOOKUPS, TRAVERSALS, AGGREGATES, PATHS = 1000, 100, 20, 100
SINGLE_WRITES, BATCHES, BATCH = 1000, 10, 1000
CLIENTS, REQUESTS = 8, 500


class Picker:
    """Chooses parameters. Each name has its own random numbers, so adding a workload leaves the
    others as they were."""

    def __init__(self, graph: Graph):
        self.graph = graph

    def number(self, name: str, count: int, below: int) -> list[int]:
        return spread(draw(f"pick {name}", count, self.graph.people), below).tolist()

    def ids(self, name: str, count: int) -> list[int]:
        return [position + 1 for position in self.number(name, count, self.graph.people)]

    def new_people(self, name: str, count: int, first: int) -> list[dict]:
        """People to add. They know existing people but nobody knows them, so answers about the
        original people stay the same while writes are running."""
        city = crowded(draw(f"pick {name} city", count, self.graph.people), CITIES).tolist()
        columns = zip(
            self.number(f"{name} age", count, AGES[1] - AGES[0]),
            city,
            self.ids(f"{name} friend", count),
            self.number(f"{name} since", count, YEARS[1] - YEARS[0]),
            strict=True,
        )
        return [
            {
                "id": id,
                "name": f"Person {id}",
                "age": AGES[0] + age,
                "city": city_name(city),
                "friend": friend,
                "since": YEARS[0] + since,
            }
            for id, (age, city, friend, since) in enumerate(columns, first)
        ]


def path_ends(pick: Picker) -> list[tuple[int, int]]:
    """Pairs of different people. For every tenth pair, nobody knows the second one, so there is
    no path."""
    graph = pick.graph
    sources, targets = pick.ids("path source", PATHS), pick.ids("path target", PATHS)
    unknown = np.flatnonzero(np.bincount(graph.target, minlength=graph.people) == 0)
    if len(unknown):
        for place, choice in enumerate(pick.number("path unknown", PATHS // 10, len(unknown))):
            targets[place * 10] = int(unknown[choice]) + 1
    return [
        (source, target if target != source else target % graph.people + 1)
        for source, target in zip(sources, targets, strict=True)
    ]


def cases(graph: Graph) -> dict:
    """The parameters and the right answers of every workload. The people whom the write workloads
    add have different ids, so those workloads can follow each other on one graph. They are checked
    by the totals afterwards."""
    reference, pick = Reference(graph), Picker(graph)
    first = graph.people + 1
    single = pick.new_people("single", SINGLE_WRITES, first)
    batched = pick.new_people("batch", BATCHES * BATCH, first + SINGLE_WRITES)

    clients = []
    added = pick.new_people("mixed", CLIENTS * REQUESTS, first + SINGLE_WRITES + len(batched))
    kinds = pick.number("mixed kind", CLIENTS * REQUESTS, 10)
    ids = pick.ids("mixed id", CLIENTS * REQUESTS)
    for client in range(CLIENTS):
        requests = []
        for i in range(client * REQUESTS, (client + 1) * REQUESTS):
            if kinds[i] < 4:
                requests.append(["lookup", {"id": ids[i]}, reference.lookup(ids[i])])
            elif kinds[i] < 8:
                requests.append(["steps_1", {"id": ids[i]}, reference.within(ids[i], 1)])
            else:
                requests.append(["write_single", {"row": added[i]}, None])
        clients.append(requests)

    result = {
        "load": reference.totals(),
        "lookup": [[{"id": id}, reference.lookup(id)] for id in pick.ids("lookup", LOOKUPS)],
    }
    for steps in (1, 2, 3):
        chosen = pick.ids(f"steps {steps}", TRAVERSALS)
        result[f"steps_{steps}"] = [[{"id": id}, reference.within(id, steps)] for id in chosen]
    ranges = zip(
        pick.number("aggregate low", AGGREGATES, 40),
        pick.number("aggregate width", AGGREGATES, 30),
        strict=True,
    )
    ranges = [(AGES[0] + low, AGES[0] + low + 1 + width) for low, width in ranges]
    result["aggregate"] = [
        [{"low": low, "high": high}, reference.by_city(low, high)] for low, high in ranges
    ]
    result["shortest_path"] = [
        [{"source": source, "target": target}, reference.distance(source, target)]
        for source, target in path_ends(pick)
    ]
    batches = [batched[i : i + BATCH] for i in range(0, len(batched), BATCH)]
    result["write_single"] = single
    result["write_batch"] = batches
    result["mixed"] = clients
    return result
