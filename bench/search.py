"""Vector search, alone and together with relationships, compared at the same quality.

An index finds most of the ten nearest people, and how many depends on how widely it searches. The
defaults differ a lot between systems, so all start equally narrow, and each one is timed with the
narrowest search that finds 95% of the right people, and with the one that finds 99%."""

import json
import time
from array import array
from collections.abc import Callable
from pathlib import Path
from statistics import median

from .asking import Wrong, check, plain, timed
from .system import Client, System

WANTED = {"95": 0.95, "99": 0.99}  # which part of the right people a search has to find
WORKLOADS = [f"{kind}_{level}" for kind in ("nearest", "nearest_known") for level in WANTED]
WORKLOADS.append("known_nearest")
NEAREST = 10  # the same as in bench/vectors.py
WIDTHS = [1, 2, 3, 4, 6, 8]  # only for systems whose width counts something larger than people
WIDTHS += [10 * step * 2**power // 2 for power in range(10) for step in (2, 3)]  # 10, 15, 20 ...
WARM_UP, LONGEST_WARM_UP = 10, 90  # seconds. Java compiles its code meanwhile.
SETTLED = 0.03  # how much the middle time may still fall from one warm-up to the next
PASSES = 3


class TooFew(Exception):
    pass


class Searches:
    def __init__(self, data: Path, system: System, alive: Callable):
        self.cases = json.loads((data / "vectors.json").read_text())
        # Client libraries send whole numbers as another type, so all parts become floats.
        for case in self.cases["nearest"]:
            case[0] = [float(part) for part in case[0]]
        for given, _ in self.cases["known_nearest"]:
            given["vector"] = [float(part) for part in given["vector"]]
        self.system, self.alive = system, alive
        self.tries: dict[int, float] = {}
        self.rounds = 0
        whole = array("q")
        whole.frombytes((data / "known.bin").read_bytes())
        self.people = whole[0]
        self.start, self.known = whole[1 : self.people + 2], whole[self.people + 2 :]

    def check_people(self, ids: list[int]) -> None:
        """At most ten different people, whether or not they are the right ones. An index may find
        fewer, and those that are missing count as not found."""
        real = all(isinstance(id, int) and 1 <= id <= self.people for id in ids)
        if len(ids) > NEAREST or len(set(ids)) != len(ids) or not real:
            raise Wrong(f"expected the ids of up to ten different people, got {ids}")

    def known_by(self, ids: list[int]) -> list[int]:
        """How many people at least one of these knows, and the sum of their ids."""
        found = {id for one in ids for id in self.known[self.start[one - 1] : self.start[one]]}
        return [len(found), sum(found)]

    def reworded(self) -> Callable[[list[float]], list[float]]:
        """Makes the vectors of a round longer than those of any other. Their directions, and so the
        right answers, stay the same, but no answer can come from a cache of earlier ones."""
        self.rounds += 1
        return lambda vector, times=self.rounds: [part * times for part in vector]

    def part_found(self, client: Client, width: int) -> float:
        """Which part of the right people a search of this width finds, over all questions."""
        if width not in self.tries:
            right, reworded = 0, self.reworded()
            for vector, expected in self.cases["nearest"]:
                ids = plain(client.nearest(reworded(vector), width))
                self.check_people(ids)
                right += len(set(ids) & set(expected))
                self.alive()
            self.tries[width] = round(right / NEAREST / len(self.cases["nearest"]), 4)
        return self.tries[width]

    def tune(self, client: Client, wanted: float) -> int:
        """The first width that finds enough. All systems try the same ones."""
        for width in WIDTHS:
            if width >= self.system.narrowest and self.part_found(client, width) >= wanted:
                return width
        best = max(self.tries.values())
        raise TooFew(f"It found at most {best:.1%} of the ten nearest people.")

    def one_pass(self, client: Client, workload: str, width: int) -> tuple[list[float], float]:
        """The times, and which part of the right people was found."""
        times, right, reworded = [], 0, self.reworded()
        for given, expected in self.cases[
            "known_nearest" if workload == "known_nearest" else "nearest"
        ]:
            if workload == "known_nearest":
                ids, took = timed(client.known_nearest, given["id"], reworded(given["vector"]))
                check(given["id"], sorted(expected), sorted(plain(ids)))
            elif workload == "nearest":
                ids, took = timed(client.nearest, reworded(given), width)
                ids = plain(ids)
                self.check_people(ids)
            else:
                (ids, *known), took = timed(client.nearest_known, reworded(given), width)
                ids = plain(ids)
                self.check_people(ids)
                check(f"whom {ids} know", self.known_by(ids), known)
            right += len(set(ids) & set(expected))
            times.append(took)
            self.alive()
        return times, round(right / NEAREST / len(times), 4)

    def warm_up(self, client: Client, workload: str, width: int) -> None:
        """Repeats the questions until the answers no longer come faster."""
        began, before = time.monotonic(), None
        while True:
            times, started = [], time.monotonic()
            while not times or time.monotonic() - started < WARM_UP:
                times += self.one_pass(client, workload, width)[0]
            now = median(times)
            if before and now > before * (1 - SETTLED):
                return
            if time.monotonic() - began > LONGEST_WARM_UP:
                return
            before = now

    def run(self, workload: str) -> dict:
        client = self.system.connect()
        kind, _, level = workload.rpartition("_")
        width = 0
        if level in WANTED:
            workload, width = kind, self.tune(client, WANTED[level])
        first, _ = self.one_pass(client, workload, width)
        self.warm_up(client, workload, width)
        later = [self.one_pass(client, workload, width) for _ in range(PASSES)]
        result = {"first": first, "later": [times for times, _ in later]}
        if width:
            default = {"width": self.system.width}
            default["found"] = self.part_found(client, self.system.width)
            result |= {"width": width, "found": later[0][1], "tries": self.tries}
            result["default"] = default
        client.close()
        return result
