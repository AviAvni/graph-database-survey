"""Generates the benchmark graph: people who know each other. The same size always gives the same
graph, on any machine. A few people have very many relationships, as in real social networks."""

import hashlib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import numpy as np

SEED = 20261227
SIZES = {"small": 10_000, "medium": 100_000, "large": 1_000_000}
RELATIONSHIPS_PER_PERSON = 10
CITIES = 50
AGES = (18, 90)  # from, up to but not including
YEARS = (1990, 2027)


def draw(stream: str, count: int, people: int) -> np.ndarray:
    """Random 32-bit integers. Only integer arithmetic follows, so nothing depends on rounding."""
    name = int.from_bytes(hashlib.sha256(stream.encode()).digest()[:8], "big")
    bits = np.random.PCG64([SEED, people, name]).random_raw(count)
    return bits >> np.uint64(32)


def spread(random: np.ndarray, count: int) -> np.ndarray:
    """Evenly over 0 to count - 1."""
    return ((random * np.uint64(count)) >> np.uint64(32)).astype(np.int64)


def crowded(random: np.ndarray, count: int) -> np.ndarray:
    """Over 0 to count - 1, with low numbers far more often."""
    return spread((random * random) >> np.uint64(32), count)


@dataclass(frozen=True)
class Graph:
    """Person i has the id i + 1. `source` and `target` hold positions, not ids."""

    age: np.ndarray
    city: np.ndarray
    source: np.ndarray
    target: np.ndarray
    since: np.ndarray

    @property
    def people(self) -> int:
        return len(self.age)


def shuffled(stream: str, people: int) -> np.ndarray:
    return np.argsort(draw(stream, people, people), kind="stable")


def pairs(people: int, count: int) -> tuple[np.ndarray, np.ndarray]:
    """Who knows whom. Nobody knows themselves, and no pair appears twice in one direction."""
    popular, active = shuffled("popular", people), shuffled("active", people)
    drawn = count + count // 4 + 1000
    while True:
        source = active[crowded(draw("source", drawn, people), people)]
        target = popular[crowded(draw("target", drawn, people), people)]
        others = source != target
        source, target = source[others], target[others]
        _, first = np.unique(source * people + target, return_index=True)
        if len(first) >= count:
            kept = np.sort(first)[:count]
            return source[kept], target[kept]
        drawn *= 2


def generate(people: int) -> Graph:
    relationships = people * RELATIONSHIPS_PER_PERSON
    source, target = pairs(people, relationships)
    return Graph(
        age=AGES[0] + spread(draw("age", people, people), AGES[1] - AGES[0]),
        city=crowded(draw("city", people, people), CITIES),
        source=source,
        target=target,
        since=YEARS[0] + spread(draw("since", relationships, people), YEARS[1] - YEARS[0]),
    )


def city_name(city: int) -> str:
    return f"City {city:02}"


def person(position: int, age: int, city: int) -> list:
    return [position + 1, f"Person {position + 1}", age, city_name(city)]


def lines(row: str, *columns: np.ndarray) -> Iterator[bytes]:
    step = 100_000
    for start in range(0, len(columns[0]), step):
        block = np.column_stack([column[start : start + step] for column in columns])
        yield (row * len(block) % tuple(block.ravel().tolist())).encode()


def write(graph: Graph, folder: Path) -> dict[str, str]:
    """Writes the two files that every system loads. Gives their SHA-256 checksums."""
    folder.mkdir(parents=True, exist_ok=True)
    ids = np.arange(1, graph.people + 1)
    files = {
        "people.csv": (
            b"id,name,age,city\n",
            lines("%d,Person %d,%d,City %02d\n", ids, ids, graph.age, graph.city),
        ),
        "knows.csv": (
            b"source,target,since\n",
            lines("%d,%d,%d\n", graph.source + 1, graph.target + 1, graph.since),
        ),
    }
    checksums = {}
    for name, (header, body) in files.items():
        checksum = hashlib.sha256(header)
        with (folder / name).open("wb") as file:
            file.write(header)
            for block in body:
                checksum.update(block)
                file.write(block)
        checksums[name] = checksum.hexdigest()
    return checksums
