"""Works out the right answers from the generated graph itself, without any database."""

import numpy as np

from .graph import Graph, city_name, person


class Reference:
    def __init__(self, graph: Graph):
        self.graph = graph
        # The targets of person i are at targets[start[i] : start[i + 1]].
        order = np.argsort(graph.source, kind="stable")
        self.targets = graph.target[order]
        degrees = np.bincount(graph.source, minlength=graph.people)
        self.start = np.concatenate([[0], np.cumsum(degrees)])

    def next(self, positions: np.ndarray) -> np.ndarray:
        """Everyone whom at least one of these people knows, with repeats."""
        begin, count = self.start[positions], np.diff(self.start)[positions]
        skipped = np.repeat(begin - np.concatenate([[0], np.cumsum(count)[:-1]]), count)
        return self.targets[skipped + np.arange(count.sum())]

    def rings(self, position: int):
        """Gives the people one step away, then those two steps away, and so on."""
        seen = np.zeros(self.graph.people, dtype=bool)
        seen[position] = True
        ring = np.array([position])
        while True:
            found = self.next(ring)
            ring = np.unique(found[~seen[found]])
            if not len(ring):
                return
            seen[ring] = True
            yield ring

    def totals(self) -> dict:
        graph = self.graph
        return {
            "people": graph.people,
            "ages": int(graph.age.sum()),
            "relationships": len(graph.source),
            "years": int(graph.since.sum()),
        }

    def lookup(self, id: int) -> list:
        return person(id - 1, int(self.graph.age[id - 1]), int(self.graph.city[id - 1]))[1:]

    def within(self, id: int, steps: int) -> list[int]:
        """How many other people can be reached in at most this many steps, and their ids' sum."""
        rings = [ring for ring, _ in zip(self.rings(id - 1), range(steps), strict=False)]
        found = np.concatenate([*rings, np.array([], dtype=np.int64)])
        return [len(found), int((found + 1).sum())]

    def by_city(self, low: int, high: int) -> list[list]:
        """City, people and total age, for ages from `low` up to but not including `high`."""
        chosen = (self.graph.age >= low) & (self.graph.age < high)
        city, age = self.graph.city[chosen], self.graph.age[chosen]
        people = np.bincount(city)
        ages = np.bincount(city, weights=age).astype(np.int64)
        return [
            [city_name(c), int(people[c]), int(ages[c])] for c in np.flatnonzero(people).tolist()
        ]

    def distance(self, source: int, target: int) -> int | None:
        """The fewest steps from one person to another, or None if there is no path."""
        for steps, ring in enumerate(self.rings(source - 1), 1):
            if (ring == target - 1).any():
                return steps
        return None
