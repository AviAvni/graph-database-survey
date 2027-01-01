"""Prepares Pokec: uv run python -m bench.pokec_data SIZE FOLDER [--record]

Downloads the anonymised data of the whole network from Stanford, and writes the same files as for
the generated graph, with the questions and their right answers. The data is not in this repository,
because it comes without a licence.

The small and medium graphs are the first 10,000 and 100,000 people and the friendships between
them. Their sizes are the same as in the benchmark of Memgraph. What a loader of our own graph needs
and Pokec does not have is filled in: a name made from the id, and for each friendship the year in
which the first of the two people registered."""

import argparse
import gzip
import hashlib
import json
import shutil
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import numpy as np

from .graph import draw, spread
from .pokec import ADULT, QUESTIONS, Links, digest

SOURCE = "https://snap.stanford.edu/data/"
FILES = {
    "soc-pokec-relationships.txt.gz":
        "1a23e0ec8a4e497752125f6b3f01696fea7fcdb696fa61d1e822faf4d0d69b14",
    "soc-pokec-profiles.txt.gz":
        "d4c6b0151cfa3571a7864ea12b06a7c5367e33ecbfe20358cf5420d76e40bad9",
}  # fmt: skip
SIZES = {"small": 10_000, "medium": 100_000, "large": 1_632_803}
CHECKSUMS = Path(__file__).with_name("pokec_checksums.json")


def download(name: str, folder: Path) -> Path:
    path = folder / name
    if not path.exists():
        request = urllib.request.Request(SOURCE + name, headers={"User-Agent": "benchmark"})
        with urllib.request.urlopen(request, timeout=300) as reply, path.open("wb") as file:
            shutil.copyfileobj(reply, file, 2**20)
    with path.open("rb") as file:
        found = hashlib.file_digest(file, "sha256").hexdigest()
    if found != FILES[name]:
        sys.exit(f"{SOURCE}{name} has changed: {found}")
    return path


class Network:
    """Person i has the id i + 1. Friendships are in order of the first person's id."""

    def __init__(self, age, city, year, source, target):
        self.age, self.city, self.year = age, city, year
        self.people = len(age)
        order = np.lexsort((target, source))
        self.source, self.target = source[order], target[order]
        degrees = np.bincount(self.source, minlength=self.people)
        self.start = np.concatenate([[0], np.cumsum(degrees)])
        # For every friendship, whether there is one in the other direction.
        keys = self.source * self.people + self.target
        back = self.target * self.people + self.source
        place = np.minimum(np.searchsorted(keys, back), max(len(keys) - 1, 0))
        self.mutual = keys[place] == back if len(keys) else np.zeros(0, dtype=bool)
        self.adult = age >= ADULT

    def friends(self, position: int) -> np.ndarray:
        return self.target[self.start[position] : self.start[position + 1]]

    def step(self, counts: np.ndarray, only=slice(None)) -> np.ndarray:
        """From the number of ways to reach each person to that after one more step."""
        source, target = self.source[only], self.target[only]
        return np.bincount(target, weights=counts[source], minlength=self.people)

    def exact(self, position: int, steps: int) -> np.ndarray:
        """Who is at the end of a path of this length on which no friendship appears twice. Counts
        all walks, and takes away those that use one twice: nobody is their own friend, so that
        takes going back and forth, or round a triangle."""
        ways = np.zeros(self.people)
        ways[position] = 1
        first = self.step(ways)
        for _ in range(steps):
            ways = self.step(ways)
        if steps >= 3:
            back = self.friends(position)[
                self.mutual[self.start[position] : self.start[position + 1]]
            ]
            returned = np.zeros(self.people)
            returned[back] = 1
            if steps == 3:  # a b a b
                ways -= returned
            else:
                ways -= self.step(returned)  # a b a b e
                ways -= self.step(first, self.mutual)  # a b e b e
                knows_start = np.zeros(self.people)
                knows_start[self.source[self.target == position]] = 1
                round_trip = np.bincount(
                    self.source, weights=knows_start[self.target], minlength=self.people
                )
                ways -= first * round_trip  # a e c a e
                ways[position] += len(back)  # a b a b a was taken away twice
        return np.flatnonzero(ways > 0)

    def up_to(self, position: int, steps: int) -> np.ndarray:
        """Who can be reached in one to so many steps. That includes the person, if a path leads
        back to them."""
        seen = np.zeros(self.people, dtype=bool)
        ring = np.array([position])
        for _ in range(steps):
            reached = np.zeros(self.people, dtype=bool)
            for one in ring.tolist():
                reached[self.friends(one)] = True
            ring = np.flatnonzero(reached & ~seen)
            seen |= reached
        return np.flatnonzero(seen)

    def distance(self, source: int, target: int, allowed: np.ndarray) -> int | None:
        """The steps of a shortest path on which everybody is allowed, with at most 15 steps."""
        if not (allowed[source] and allowed[target]):
            return None
        seen = ~allowed
        ring = np.zeros(self.people, dtype=bool)
        ring[source] = True
        for steps in range(1, 16):
            seen = seen | ring
            ring = (self.step(ring.astype(float)) > 0) & ~seen
            if ring[target]:
                return steps
            if not ring.any():
                return None
        return None


def read(size: str, raw: Path) -> Network:
    people = SIZES[size]
    with gzip.open(download("soc-pokec-relationships.txt.gz", raw)) as file:
        parts = []
        while block := file.read(2**26):
            block += file.readline()
            pairs = np.array(block.split(), dtype=np.int64).reshape(-1, 2) - 1
            parts.append(pairs[(pairs < people).all(axis=1)])
    friends = np.concatenate(parts)
    age, year = np.zeros(people, dtype=np.int64), np.zeros(people, dtype=np.int64)
    city = [""] * people
    with gzip.open(download("soc-pokec-profiles.txt.gz", raw), "rt", encoding="utf-8") as file:
        for line in file:
            id, _, _, _, region, _, registered, years, _ = line.split("\t", 8)
            if (place := int(id) - 1) < people:
                age[place] = 0 if years == "null" else int(years)
                year[place] = 0 if registered == "null" else int(registered[:4])
                # Some loaders split at every comma.
                city[place] = "unknown" if region == "null" else region.replace(", ", " - ")
    return Network(age, city, year, friends[:, 0], friends[:, 1])


class Chooser:
    """Chooses people. Each question has its own random numbers."""

    def __init__(self, network: Network):
        self.network = network

    def numbers(self, name: str, count: int, below: int) -> list[int]:
        return spread(draw(f"pokec {name}", count, self.network.people), below).tolist()

    def people(self, name: str, count: int) -> list[int]:
        return self.numbers(name, count, self.network.people)

    def pairs(self, name: str, count: int) -> list[tuple[int, int]]:
        sources, targets = self.people(f"{name} from", count), self.people(f"{name} to", count)
        return [
            (one, other if one != other else (other + 1) % self.network.people)
            for one, other in zip(sources, targets, strict=True)
        ]


def answers(network: Network, links: Links) -> dict:
    """What is asked, and the right answers."""
    pick, age = Chooser(network), network.age
    times = {question.id: question.times for question in QUESTIONS.values()}
    everybody = np.ones(network.people, dtype=bool)

    def person(place: int) -> list:
        return [place + 1, f"Person {place + 1}", int(age[place]), network.city[place]]

    def ids(places: np.ndarray) -> list:
        return digest([[id] for id in (places + 1).tolist()])

    def by_age(chosen: np.ndarray) -> list:
        ages, counts = np.unique(age[chosen], return_counts=True)
        return digest(np.column_stack([ages, counts]).tolist())

    def for_people(id: str, answer) -> None:
        chosen = pick.people(id, times[id])
        found[id] = [[{"id": place + 1}, answer(place)] for place in chosen]

    found: dict = {}
    for_people("person", lambda place: digest([person(place)]))
    for_people("person_later", lambda place: digest([person(place)]))
    for_people("any_friend", lambda place: len(network.friends(place)) > 0)
    average = round(int(age.sum()) / network.people, 6)
    for id, answer in {
        "ages": by_age(everybody),
        "ages_adults": by_age(network.adult),
        "ages_distinct": digest([[len(np.unique(age))]]),
        "count": digest([[network.people] * 2]),
        "age_range": [int(age.min()), int(age.max()), average],
    }.items():
        found[id] = [[{}, answer]] * times[id]
    for steps in (1, 2, 3, 4):
        for_people(f"exact_{steps}", lambda place, n=steps: ids(network.exact(place, n)))

        def adults_at(place: int, n: int = steps) -> list:
            reached = network.exact(place, n)
            return ids(reached[network.adult[reached]])

        for_people(f"exact_{steps}_adults", adults_at)
    for steps, adults, details in (
        (2, False, False), (2, True, False), (2, False, True), (2, True, True), (3, True, True),
        (4, True, True),
    ):  # fmt: skip

        def reached(place: int, n: int = steps, adults: bool = adults, details=details) -> list:
            places = network.up_to(place, n)
            if adults:
                places = places[network.adult[places]]
            return digest([person(one) for one in places.tolist()]) if details else ids(places)

        for_people(
            f"up_to_{steps}{'_adults' if adults else ''}{'_details' if details else ''}", reached
        )

    def mutual(place: int) -> list:
        mine = slice(network.start[place], network.start[place + 1])
        back = network.target[mine][network.mutual[mine]].tolist()
        year = network.year
        return digest([[int(year[place]), one + 1, int(year[one])] for one in back])

    for_people("mutual", mutual)

    befriended = np.bincount(network.target, minlength=network.people)

    def pattern(place: int) -> bool:
        """Whether the last person of some path has one more friend than the path uses."""
        for used, fourth in links.ends(place + 1):
            if befriended[fourth - 1] > sum(end == fourth for _, end in used):
                return True
        return False

    for_people("pattern", pattern)

    def paths(id: str, pairs: list[tuple[int, int]], answer) -> None:
        found[id] = [
            [{"source": one + 1, "target": other + 1}, answer(one, other)] for one, other in pairs
        ]

    paths("path", pick.pairs("path", times["path"]), lambda *p: network.distance(*p, everybody))
    # Most people have not given their age, so of random pairs few would be connected by adults.
    grown = np.flatnonzero(network.adult)
    chosen = pick.numbers("adult ends", 2 * times["path_adults"], len(grown))
    ends = grown[chosen].tolist()
    pairs = [
        (one, other) if one != other else (one, int(grown[0]))
        for one, other in zip(ends[::2], ends[1::2], strict=True)
    ]
    pairs[::5] = pick.pairs("path_adults", len(pairs[::5]))
    paths("path_adults", pairs, lambda *p: network.distance(*p, network.adult))

    # Few random pairs are two steps apart, so four of five pairs are chosen among those that are.
    pairs = pick.pairs("all_paths", times["all_paths"])
    which = pick.numbers("all_paths end", len(pairs), 2**31)
    for place, (one, _) in enumerate(pairs):
        reached = network.up_to(one, 2)
        reached = reached[reached != one]
        if place % 5 and len(reached):
            pairs[place] = (one, int(reached[which[place] % len(reached)]))

    def all_paths(one: int, other: int) -> list:
        friends = network.friends(one)
        if other in friends:
            return digest([[[one + 1, other + 1]]])
        between = [middle for middle in friends.tolist() if other in network.friends(middle)]
        return digest([[[one + 1, middle + 1, other + 1]] for middle in between])

    paths("all_paths", pairs, all_paths)

    def writes(id: str, given: list[dict], changed: list[int]) -> None:
        found[id] = {"given": given, "changed": changed}

    # New ids, because some systems want an id to be unique in the whole graph.
    guests = range(network.people + 1, network.people + 1 + times["add_person"])
    writes("add_person", [{"id": id} for id in guests], [len(guests), sum(guests)])
    writes("add_empty", [{}] * times["add_empty"], [times["add_empty"]])
    writes("add_big", [{}] * times["add_big"], [times["add_big"], 42 * times["add_big"]])
    many = 100 * times["add_100_big"]
    writes("add_100_big", [{}] * times["add_100_big"], [many, 42 * many])
    for id in ("add_friend", "add_friend_only"):
        pairs = [(one + 1, other + 1) for one, other in pick.pairs(id, times[id])]
        ones, others = zip(*pairs, strict=True)
        given = [{"source": one, "target": other} for one, other in pairs]
        writes(id, given, [len(pairs), sum(ones), sum(others)])
    writes("add_pattern", [{}] * times["add_pattern"], [times["add_pattern"]])
    # Different people, so that every change can be counted.
    both = times["change"] + times["change_any"]
    changed = [id + 1 for id in dict.fromkeys(pick.people("change", 2 * both))][:both]
    for id, some in (
        ("change", changed[: times["change"]]),
        ("change_any", changed[times["change"] :]),
    ):
        writes(id, [{"id": one} for one in some], [len(some), sum(some)])
    return found


def write(network: Network, folder: Path) -> dict[str, str]:
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "people.csv").open("w", encoding="utf-8") as file:
        file.write("id,name,age,city\n")
        for id, (age, city) in enumerate(zip(network.age.tolist(), network.city, strict=True), 1):
            file.write(f"{id},Person {id},{age},{city}\n")
    years = network.year[network.source]
    with (folder / "knows.csv").open("w") as file:
        file.write("source,target,since\n")
        for begin in range(0, len(years), 100_000):
            part = slice(begin, begin + 100_000)
            rows = np.column_stack([network.source[part] + 1, network.target[part] + 1])
            rows = np.column_stack([rows, years[part]])
            file.write("%d,%d,%d\n" * len(rows) % tuple(rows.ravel().tolist()))
    numbers = [[network.people], network.start, network.age, network.target + 1]
    (folder / "links.bin").write_bytes(np.concatenate(numbers).astype(np.int32).tobytes())
    load = {
        "people": network.people,
        "ages": int(network.age.sum()),
        "relationships": len(years),
        "years": int(years.sum()),
    }
    (folder / "cases.json").write_text(json.dumps({"load": load}))
    found = answers(network, Links(folder / "links.bin"))
    (folder / "pokec.json").write_text(json.dumps(found, separators=(",", ":")))
    names = ("people.csv", "knows.csv", "links.bin", "cases.json", "pokec.json")
    return {name: hashlib.sha256((folder / name).read_bytes()).hexdigest() for name in names}


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m bench.pokec_data", description=__doc__)
    parser.add_argument("size", choices=SIZES)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--raw", type=Path, help="keeps the downloads here and uses them again")
    parser.add_argument("--record", action="store_true", help="after a change on purpose")
    options = parser.parse_args()
    started = time.monotonic()
    with tempfile.TemporaryDirectory() as temporary:
        found = write(read(options.size, options.raw or Path(temporary)), options.folder)
    kept = json.loads(CHECKSUMS.read_text()) if CHECKSUMS.exists() else {}
    if options.record:
        CHECKSUMS.write_text(json.dumps(kept | {options.size: found}, indent=2) + "\n")
    elif found != kept[options.size]:
        (options.folder / "cases.json").unlink()
        sys.exit("The graph or the answers differ from bench/pokec_checksums.json.")
    print(f"Pokec, {options.size}: {time.monotonic() - started:.0f} s")


if __name__ == "__main__":
    main()
