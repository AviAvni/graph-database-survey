"""Vector search, alone and together with relationships, compared at the same quality.

An index finds most of the ten nearest people, and how many depends on how widely it searches. The
defaults differ a lot between systems, so each one searches as widely as it needs to find 95% of
the right people, and is timed with that."""

import json
import time
from array import array
from collections.abc import Callable
from pathlib import Path

from .asking import Wrong, check, plain, timed
from .system import Client, System

WORKLOADS = ["nearest", "nearest_known", "known_nearest"]
NEAREST = 10  # the same as in bench/vectors.py
WANTED = 0.95  # of the right people
WIDEST = 5120
WARM_UP = 10  # seconds, as in bench/measure.py
PASSES = 3


class TooFew(Exception):
    pass


class Searches:
    def __init__(self, data: Path, system: System, alive: Callable):
        self.cases = json.loads((data / "vectors.json").read_text())
        # Client libraries send whole numbers as another type, so all parts become floats.
        for case in [*self.cases["tuning"], *self.cases["nearest"]]:
            case[0] = [float(part) for part in case[0]]
        for given, _ in self.cases["known_nearest"]:
            given["vector"] = [float(part) for part in given["vector"]]
        self.system, self.alive = system, alive
        self.tries: list[dict] = []
        whole = array("q")
        whole.frombytes((data / "known.bin").read_bytes())
        self.people = whole[0]
        self.start, self.known = whole[1 : self.people + 2], whole[self.people + 2 :]

    def check_people(self, ids: list[int]) -> None:
        """Ten different people, whether or not they are the right ones."""
        real = all(isinstance(id, int) and 1 <= id <= self.people for id in ids)
        if len(ids) != NEAREST or len(set(ids)) != NEAREST or not real:
            raise Wrong(f"expected the ids of ten different people, got {ids}")

    def known_by(self, ids: list[int]) -> list[int]:
        """How many people at least one of these knows, and the sum of their ids."""
        found = {id for one in ids for id in self.known[self.start[one - 1] : self.start[one]]}
        return [len(found), sum(found)]

    def tune(self, client: Client) -> int:
        """The first width that finds enough, starting with the default and doubling it."""
        width = self.system.width
        while not self.tries or self.tries[-1]["found"] < WANTED:
            if width > WIDEST:
                best = max(each["found"] for each in self.tries)
                raise TooFew(f"It found at most {best:.0%} of the ten nearest people.")
            right = 0
            for vector, expected in self.cases["tuning"]:
                ids = plain(client.nearest(vector, width))
                self.check_people(ids)
                right += len(set(ids) & set(expected))
                self.alive()
            found = right / NEAREST / len(self.cases["tuning"])
            self.tries.append({"width": width, "found": round(found, 4)})
            width *= 2
        return self.tries[-1]["width"]

    def one_pass(self, client: Client, workload: str, width: int) -> tuple[list[float], float]:
        """The times, and which part of the right people was found."""
        times, right = [], 0
        for given, expected in self.cases[
            "known_nearest" if workload == "known_nearest" else "nearest"
        ]:
            if workload == "known_nearest":
                ids, took = timed(client.known_nearest, given["id"], given["vector"])
                check(given["id"], sorted(expected), sorted(plain(ids)))
            elif workload == "nearest":
                ids, took = timed(client.nearest, given, width)
                ids = plain(ids)
                self.check_people(ids)
            else:
                (ids, *known), took = timed(client.nearest_known, given, width)
                ids = plain(ids)
                self.check_people(ids)
                check(f"whom {ids} know", self.known_by(ids), known)
            right += len(set(ids) & set(expected))
            times.append(took)
            self.alive()
        return times, round(right / NEAREST / len(times), 4)

    def run(self, workload: str) -> dict:
        client = self.system.connect()
        width = 0 if workload == "known_nearest" else self.tune(client)
        first, _ = self.one_pass(client, workload, width)
        started = time.monotonic()
        while time.monotonic() - started < WARM_UP:
            self.one_pass(client, workload, width)
        later = [self.one_pass(client, workload, width) for _ in range(PASSES)]
        client.close()
        result = {"first": first, "later": [times for times, _ in later]}
        if width:
            result |= {"width": width, "found": later[0][1], "tries": self.tries}
        return result
