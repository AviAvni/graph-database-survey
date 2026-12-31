"""Sends one request to a client and checks the answer. Every part of the benchmark uses this."""

import time
from collections.abc import Callable

from .system import Client, Retry


class Wrong(Exception):
    pass


def plain(answer):
    """Lists instead of tuples, and 12 instead of 12.0. Nothing else is forgiven."""
    if isinstance(answer, list | tuple):
        return [plain(part) for part in answer]
    if isinstance(answer, float) and answer.is_integer():
        return int(answer)
    return answer


def check(given: object, expected: object, answer: object) -> None:
    if plain(answer) != expected or isinstance(answer, bool):
        text = f"for {given}: expected {expected}, got {plain(answer)}"
        raise Wrong(text if len(text) < 600 else text[:600] + " ...")


def ask(client: Client, workload: str, given: dict) -> object:
    match workload:
        case "lookup":
            return client.lookup(given["id"])
        case "steps_1" | "steps_2" | "steps_3":
            return client.within(given["id"], int(workload[-1]))
        case "aggregate":
            return client.by_city(given["low"], given["high"])
        case "shortest_path":
            return client.distance(given["source"], given["target"])
    raise ValueError(workload)


def timed(function: Callable, *arguments) -> tuple[object, float]:
    """The result, and the time in milliseconds."""
    started = time.perf_counter_ns()
    result = function(*arguments)
    return result, round((time.perf_counter_ns() - started) / 1e6, 4)


def add(write: Callable, rows: list[dict] | dict) -> int:
    """Writes, again if it is refused because of another write. Gives how often that happened."""
    for attempt in range(1000):
        try:
            write(rows)
            return attempt
        except Retry:
            time.sleep(min(0.001 * 2**attempt, 0.05))
    raise RuntimeError("a write was refused 1,000 times because of other writes")
