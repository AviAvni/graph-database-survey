"""Runs one system and writes down what happened, one JSON line at a time. bench/run.py starts it
and watches it, because a database inside this process can take the process down with it."""

import argparse
import importlib
import json
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .system import Client, Retry, System, Unsupported, memory_used
from .workloads import READS

WARM_UP = 10  # seconds of the same requests, untimed. Java compiles its hot code meanwhile.
LATER_PASSES, LATER_SECONDS = 3, 30  # whichever comes first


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


class Log:
    def __init__(self, path: Path):
        self.file = path.open("a", buffering=1)
        self.pulse = path.with_name("pulse")

    def write(self, **event) -> None:
        self.file.write(json.dumps(event) + "\n")

    def alive(self) -> None:
        """Tells the watcher that a request has just finished."""
        self.pulse.touch()


def timed(function: Callable, *arguments) -> tuple[object, float]:
    """The result, and the time in milliseconds."""
    started = time.perf_counter_ns()
    result = function(*arguments)
    return result, round((time.perf_counter_ns() - started) / 1e6, 4)


class Run:
    def __init__(self, system: System, cases: dict, log: Log):
        self.system, self.cases, self.log = system, cases, log
        self.expected = [cases["load"][k] for k in ("people", "ages", "relationships", "years")]
        self.retries = 0
        self.lock = threading.Lock()

    def one_pass(self, client: Client, workload: str) -> list[float]:
        times = []
        for given, expected in self.cases[workload]:
            answer, took = timed(ask, client, workload, given)
            check(given, expected, answer)
            times.append(took)
            self.log.alive()
        return times

    def read(self, workload: str) -> dict:
        client = self.system.connect()
        first = self.one_pass(client, workload)
        started = time.monotonic()
        while time.monotonic() - started < WARM_UP:
            self.one_pass(client, workload)
        later, started = [], time.monotonic()
        while len(later) < LATER_PASSES and time.monotonic() - started < LATER_SECONDS:
            later.append(self.one_pass(client, workload))
        client.close()
        return {"first": first, "later": later}

    def add(self, write: Callable, rows: list[dict] | dict) -> None:
        for attempt in range(1000):
            try:
                return write(rows)
            except Retry:
                with self.lock:
                    self.retries += 1
                time.sleep(min(0.001 * 2**attempt, 0.05))
        raise RuntimeError("a write was refused 1,000 times because of other writes")

    def added(self, rows: list[dict]) -> None:
        """Checks the totals after these people were added."""
        self.expected[0] += len(rows)
        self.expected[1] += sum(row["age"] for row in rows)
        self.expected[2] += len(rows)
        self.expected[3] += sum(row["since"] for row in rows)
        if rows:
            self.log.write(check="the totals")  # this may take longer than a request
            self.log.alive()
        client = self.system.connect()
        check("the totals", self.expected, client.totals())
        client.close()

    def write_single(self) -> dict:
        client, times = self.system.connect(), []
        for row in self.cases["write_single"]:
            times.append(timed(self.add, client.write_one, row)[1])
            self.log.alive()
        client.close()
        self.added(self.cases["write_single"])
        return {"first": times}

    def write_batch(self) -> dict:
        client, times = self.system.connect(), []
        for rows in self.cases["write_batch"]:
            times.append(timed(self.add, client.write_many, rows)[1])
            self.log.alive()
        client.close()
        self.added([row for rows in self.cases["write_batch"] for row in rows])
        return {"first": times}

    def mixed(self) -> dict:
        self.retries = 0
        clients = self.cases["mixed"]
        together = threading.Barrier(len(clients))

        def one(requests: list) -> list[list]:
            client, times = connect(), []
            together.wait(timeout=60)
            for workload, given, expected in requests:
                if workload == "write_single":
                    _, took = timed(self.add, client.write_one, given["row"])
                else:
                    answer, took = timed(ask, client, workload, given)
                    check(given, expected, answer)
                times.append([workload, took])
                self.log.alive()
            client.close()
            return times

        with self.system.many_clients() as connect, ThreadPoolExecutor(len(clients)) as pool:
            started = time.perf_counter()
            times = [time for found in pool.map(one, clients) for time in found]
            seconds = round(time.perf_counter() - started, 4)
        self.added([g["row"] for c in clients for w, g, _ in c if w == "write_single"])
        kinds = {workload: [t for w, t in times if w == workload] for workload, _ in times}
        return {"seconds": seconds, "requests": len(times), "kinds": kinds, "retries": self.retries}

    def workload(self, workload: str) -> bool:
        """Runs one workload and logs the outcome. False if the database can no longer be used."""
        self.log.write(start=workload)
        self.log.alive()
        try:
            result = self.read(workload) if workload in READS else getattr(self, workload)()
        except Unsupported as reason:
            self.log.write(done=workload, status="unsupported", detail=str(reason))
        except Wrong as difference:
            self.log.write(done=workload, status="wrong", detail=str(difference))
            return workload in READS
        except Exception as error:
            self.log.write(done=workload, status="error", detail=self.system.reason(error))
            return False
        else:
            self.log.write(done=workload, status="ok", **result)
        return True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("system")
    parser.add_argument("data", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--synced", action="store_true")
    parser.add_argument("--workloads", nargs="*", default=[])
    options = parser.parse_args()
    system: System = importlib.import_module(f"bench.systems.{options.system}").SYSTEM()
    log = Log(options.out / "events.jsonl")
    cases = json.loads((options.data / "cases.json").read_text())
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
        folder = Path(temporary)
        (folder / "files").mkdir()
        (folder / "database").mkdir()
        files = [options.data / "people.csv", options.data / "knows.csv"]
        files = system.convert(*files, folder / "files")
        with system.running(folder / "database", options.synced):
            log.write(start="load")
            log.alive()
            try:
                _, took = timed(system.load, *files)
            except Exception as error:
                traceback.print_exc()
                log.write(done="load", status="error", detail=system.reason(error))
                sys.exit(4)
            run = Run(system, cases, log)
            try:
                run.added([])
            except Wrong as difference:
                log.write(done="load", status="wrong", detail=str(difference))
                sys.exit(3)
            except Exception as error:
                traceback.print_exc()
                detail = f"Its data could not be counted after loading. {system.reason(error)}"
                log.write(done="load", status="error", detail=detail)
                sys.exit(4)
            sizes = {"disk": system.disk(), "memory": memory_used()}
            log.write(done="load", status="ok", seconds=round(took / 1000, 4), **sizes)
            for workload in options.workloads:
                if not run.workload(workload):
                    sys.exit(4)


if __name__ == "__main__":
    main()
