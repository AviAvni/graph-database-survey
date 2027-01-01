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

from . import pokec, search
from .asking import Wrong, add, ask, check, timed
from .clients import crowd
from .system import Client, System, Unsupported, memory_used
from .workloads import READS

WARM_UP = 10  # seconds of the same requests, untimed. Java compiles its hot code meanwhile.
LATER_PASSES, LATER_SECONDS = 3, 30  # whichever comes first
ONCE, TOO_LONG = 600, 1800  # seconds for one pass. It is not repeated, or it is stopped.


class TooSlow(Exception):
    pass


class Log:
    def __init__(self, path: Path):
        self.file = path.open("a", buffering=1)
        self.pulse = path.with_name("pulse")

    def write(self, **event) -> None:
        self.file.write(json.dumps(event) + "\n")

    def alive(self) -> None:
        """Tells the watcher that a request has just finished."""
        self.pulse.touch()


class Run:
    def __init__(self, system: System, cases: dict, log: Log):
        self.system, self.cases, self.log = system, cases, log
        self.expected = [cases["load"][k] for k in ("people", "ages", "relationships", "years")]
        self.searches: search.Searches  # only set if vectors were loaded
        self.pokec: pokec.Asking  # only set if Pokec was loaded
        self.free_id = self.expected[0] + 1  # when no other workload has added people
        self.retries = 0
        self.lock = threading.Lock()

    def one_pass(self, client: Client, workload: str) -> list[float]:
        times, started = [], time.monotonic()
        for given, expected in self.cases[workload]:
            answer, took = timed(ask, client, workload, given)
            check(given, expected, answer)
            times.append(took)
            self.log.alive()
            if time.monotonic() - started > TOO_LONG:
                count = f"{len(times)} of {len(self.cases[workload])} questions"
                raise TooSlow(f"{count} took more than {TOO_LONG // 60} minutes")
        return times

    def read(self, workload: str) -> dict:
        client = self.system.connect()
        started = time.monotonic()
        first = self.one_pass(client, workload)
        if time.monotonic() - started > ONCE:
            client.close()
            return {"first": first, "later": [first]}
        started = time.monotonic()
        while time.monotonic() - started < WARM_UP:
            self.one_pass(client, workload)
        later, started = [], time.monotonic()
        while len(later) < LATER_PASSES and time.monotonic() - started < LATER_SECONDS:
            later.append(self.one_pass(client, workload))
        client.close()
        return {"first": first, "later": later}

    def add(self, write: Callable, rows: list[dict] | dict) -> None:
        if refused := add(write, rows):
            with self.lock:
                self.retries += refused

    def added(self, rows: list[dict]) -> None:
        """Checks the totals after these people were added."""
        ages, years = (sum(row[key] for row in rows) for key in ("age", "since"))
        self.totals([len(rows), ages, len(rows), years])

    def totals(self, added: list[int]) -> None:
        self.expected = [before + more for before, more in zip(self.expected, added, strict=True)]
        if any(added):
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

    def clients(self, workload: str) -> dict:
        """The mixed requests again, from this many clients and for a fixed time."""
        requests = [request for each in self.cases["mixed"] for request in each]
        count = int(workload.split("_")[1])
        found = crowd(self.system, requests, count, self.free_id, self.log.alive)
        self.free_id = found.pop("next_id")
        self.totals(found.pop("added"))
        return found

    def workload(self, workload: str) -> bool:
        """Runs one workload and logs the outcome. False if the database can no longer be used."""
        self.log.write(start=workload)
        self.log.alive()
        try:
            if workload in READS:
                result = self.read(workload)
            elif workload in search.WORKLOADS:
                result = self.searches.run(workload)
            elif workload.startswith("pokec_"):
                result = self.pokec.run(workload)
            elif workload.startswith("clients_"):
                result = self.clients(workload)
            else:
                result = getattr(self, workload)()
        except Unsupported as reason:
            self.log.write(done=workload, status="unsupported", detail=str(reason))
        except Wrong as difference:
            self.log.write(done=workload, status="wrong", detail=str(difference))
            return workload in READS or workload in pokec.READS
        except (TooSlow, pokec.TooSlow) as reason:
            self.log.write(done=workload, status="timeout", detail=str(reason))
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
        vectors = options.data / "vectors.csv" if options.workloads[0] in search.WORKLOADS else None
        if vectors:
            system.convert_vectors(vectors, folder / "files")

        def load() -> None:
            system.load(*files)
            if vectors:
                system.add_vectors(vectors)

        with system.running(folder / "database", options.synced):
            log.write(start="load")
            log.alive()
            try:
                _, took = timed(load)
            except Exception as error:
                traceback.print_exc()
                log.write(done="load", status="error", detail=system.reason(error))
                sys.exit(4)
            run = Run(system, cases, log)
            if vectors:
                run.searches = search.Searches(options.data, system, log.alive)
            if options.workloads[0].startswith("pokec_"):
                run.pokec = pokec.Asking(options.data, system, log.alive)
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
