"""Vectors for the people of the benchmark graph, questions about them, and the right answers.

uv run python -m bench.vectors SIZE FOLDER       adds the files to a graph that is already there
uv run python -m bench.vectors --record FOLDER   writes the checksums again, after a change

Each vector is made of a topic, a part of that topic, and some noise, so people form groups, as
texts do whose vectors come from a language model. Everything is an integer."""

import argparse
import hashlib
import json
import sys
from pathlib import Path

import numpy as np

from .graph import SIZES, Graph, crowded, draw, generate, spread
from .reference import Reference

DIMENSIONS = 128
TOPICS, PARTS = 100, 100  # parts per topic
TUNING, QUESTIONS = 100, 200
NEAREST = 10
CHECKSUMS = Path(__file__).with_name("vector_checksums.json")


def numbers(stream: str, rows: int, below: int) -> np.ndarray:
    """Rows of evenly spread integers from -below to below - 1."""
    drawn = spread(draw(f"vector {stream}", rows * DIMENSIONS, 0), 2 * below) - below
    return drawn.reshape(rows, DIMENSIONS)


def vectors(stream: str, count: int) -> np.ndarray:
    topic = crowded(draw(f"vector {stream} topic", count, 0), TOPICS)
    part = topic * PARTS + spread(draw(f"vector {stream} part", count, 0), PARTS)
    noise = numbers(f"{stream} noise", count, 32)
    return numbers("topics", TOPICS, 64)[topic] + numbers("parts", TOPICS * PARTS, 48)[part] + noise


def directions(rows: np.ndarray) -> np.ndarray:
    return rows / np.linalg.norm(rows, axis=1, keepdims=True)


def closest(similarity: np.ndarray, count: int = NEAREST) -> np.ndarray:
    """Positions of the highest values, the highest first."""
    return np.argsort(-similarity, kind="stable")[:count]


def cases(graph: Graph, people: np.ndarray) -> dict:
    """Two kinds of questions. For `nearest` the answers are the ids of the ten people whose
    vectors point most nearly the same way. For `known_nearest` only the people count whom somebody
    can reach in at most two steps. Those answers have to be exactly right, so questions whose
    tenth and eleventh person are almost equally close are left out."""
    asked = vectors("questions", TUNING + QUESTIONS)
    everybody, wanted = directions(people), directions(asked)
    found = [
        [vector.tolist(), (closest(everybody @ direction) + 1).tolist()]
        for vector, direction in zip(asked, wanted, strict=True)
    ]
    reference, known = Reference(graph), []
    starts = spread(draw("vector starts", 20 * QUESTIONS, graph.people), graph.people)
    for start in starts.tolist():
        rings = [ring for ring, _ in zip(reference.rings(start), range(2), strict=False)]
        if not rings or len(reached := np.concatenate(rings)) <= NEAREST:
            continue
        number = len(known)
        similarity = everybody[reached] @ wanted[number]
        order = closest(similarity, NEAREST + 1)
        if similarity[order[-2]] - similarity[order[-1]] < 1e-5:
            continue
        ids = (reached[order[:-1]] + 1).tolist()
        known.append([{"id": start + 1, "vector": asked[number].tolist()}, ids])
        if len(known) == QUESTIONS:
            break
    return {"tuning": found[:TUNING], "nearest": found[TUNING:], "known_nearest": known}


def prepare(size: str, folder: Path) -> dict[str, str]:
    """Writes the files next to those of the graph. Gives their checksums."""
    folder.mkdir(parents=True, exist_ok=True)
    graph = generate(SIZES[size])
    people = vectors("people", graph.people)
    reference = Reference(graph)
    row = ",".join(["%d"] * DIMENSIONS) + "\n"
    with (folder / "vectors.csv").open("w") as file:  # line n is the vector of the person n
        for start in range(0, len(people), 10_000):
            block = people[start : start + 10_000]
            file.write(row * len(block) % tuple(block.ravel().tolist()))
    # Whom everybody knows, to check answers without a library: the number of people, where each
    # person's part starts, one more number for the end, and then the ids.
    whole = np.concatenate([[graph.people], reference.start, reference.targets + 1]).astype("<i8")
    (folder / "known.bin").write_bytes(whole.tobytes())
    (folder / "vectors.json").write_text(json.dumps(cases(graph, people), separators=(",", ":")))
    return {
        name: hashlib.sha256((folder / name).read_bytes()).hexdigest()
        for name in ("vectors.csv", "known.bin", "vectors.json")
    }


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m bench.vectors", description=__doc__)
    parser.add_argument("size", nargs="?", choices=SIZES)
    parser.add_argument("folder", nargs="?", type=Path)
    parser.add_argument("--record", type=Path, help="a folder for the files meanwhile")
    options = parser.parse_args()
    if options.record:
        found = {size: prepare(size, options.record / size) for size in ("small", "medium")}
        CHECKSUMS.write_text(json.dumps(found, indent=2) + "\n")
        return
    if not (options.size and options.folder):
        parser.error("give a size and a folder")
    if prepare(options.size, options.folder) != json.loads(CHECKSUMS.read_text())[options.size]:
        sys.exit("The vectors differ from bench/vector_checksums.json. Do not use them.")
    print(f"{options.size}: the vectors match the recorded checksums")


if __name__ == "__main__":
    main()
