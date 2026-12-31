"""The mixed requests from 1, 4, 16 and 64 clients at once, for a fixed time each.

Clients of a server are processes of their own, because threads of one Python program take turns
and would be slower than many databases. Clients of an embedded system are threads, because the
database is part of the program."""

import multiprocessing
import queue
import threading
import time
from contextlib import nullcontext
from pathlib import Path

from .asking import Wrong, add, ask, check, timed
from .system import System, Unsupported, processor_seconds

COUNTS = [1, 4, 16, 64]
WORKLOADS = [f"clients_{count}" for count in COUNTS]
WARM_UP, MEASURED = 3, 10  # seconds
PATIENCE = 120  # seconds for the last request of every client


def one_client(connect, requests: list, clients: int, first_id: int, number: int, ready) -> dict:
    """Sends requests until the time is up. Every client starts at another place in the list."""
    client = connect()
    times: list[tuple[str, float]] = []
    count = ages = years = retries = 0
    position = number * len(requests) // clients
    ready.wait(timeout=PATIENCE)
    started = time.monotonic()
    while (now := time.monotonic()) < started + WARM_UP + MEASURED:
        workload, given, expected = requests[position % len(requests)]
        position += 1
        if workload == "write_single":
            row = given["row"] | {"id": first_id + number + count * clients}
            refused, took = timed(add, client.write_one, row)
            count, ages, years = count + 1, ages + row["age"], years + row["since"]
            retries += refused
        else:
            answer, took = timed(ask, client, workload, given)
            check(given, expected, answer)
        if now >= started + WARM_UP:
            times.append((workload, took))
    client.close()
    return {
        "times": times,
        "added": [count, ages, count, years],
        "next_id": first_id + number + count * clients,
        "retries": retries,
    }


def client_process(copy: tuple, results, ready, *work) -> None:
    """The whole life of a process that is one client of a server."""
    kind, state = copy
    system = kind()
    vars(system).update(state)
    client_worker(system, system.connect, results, ready, *work, reconnect=True)


def client_worker(system: System, connect, results, ready, *work, reconnect=False) -> None:
    try:
        if reconnect:
            system.reconnect()
        results.put(one_client(connect, *work, ready))
    except Exception as error:
        results.put(error if isinstance(error, Wrong | Unsupported) else system.reason(error))
        ready.abort()


def machine_seconds() -> tuple[float, float] | None:
    """How long the machine's processors were busy, and how long they were there."""
    stat = Path("/proc/stat")
    if not stat.exists():
        return None
    ticks = [int(part) for part in stat.read_text().splitlines()[0].split()[1:9]]
    return sum(ticks) - ticks[3] - ticks[4], sum(ticks)  # 3 and 4 are idle and waiting for a disk


def middle_and_high(times: list[float]) -> dict:
    times = sorted(times)
    return {"median": times[len(times) // 2], "high": times[len(times) * 99 // 100]}


def crowd(system: System, requests: list, clients: int, first_id: int, alive) -> dict:
    """What the clients saw, how many processors the database used meanwhile, and which part of the
    whole machine was busy. The last two tell whether the clients could have asked for more."""
    server = system.kind == "server"
    system.allow(clients)
    # New processes instead of copies of this one, whose client libraries may have threads.
    make = multiprocessing.get_context("spawn") if server else threading
    results = make.Queue() if server else queue.Queue()
    ready = make.Barrier(clients + 1)
    work = (results, ready, requests, clients, first_id)

    with nullcontext() if server else system.many_clients() as connect:
        if server:
            copy = system.copy_for_a_process()
            start, target, first = make.Process, client_process, (copy,)
        else:
            start, target, first = threading.Thread, client_worker, (system, connect)
        workers = [
            start(target=target, args=(*first, *work, n), daemon=True) for n in range(clients)
        ]
        for worker in workers:
            worker.start()
        used = []
        try:
            ready.wait(timeout=PATIENCE)
            for seconds in (WARM_UP, MEASURED):
                time.sleep(seconds)
                used.append((time.monotonic(), processor_seconds(), machine_seconds()))
                alive()
        except threading.BrokenBarrierError:
            pass  # the client that failed says why
        found = []
        for _ in workers:
            result = results.get(timeout=PATIENCE)
            alive()
            if isinstance(result, Exception):
                raise result
            if isinstance(result, str):
                if "BrokenBarrier" in result:
                    continue  # another client failed first
                raise RuntimeError(result)
            found.append(result)
        for worker in workers:
            worker.join(timeout=PATIENCE)
    if len(found) < clients:
        raise RuntimeError("the clients could not start together")
    return summary(found, used)


def summary(found: list[dict], used: list[tuple]) -> dict:
    times = [time for each in found for time in each["times"]]
    (began, database, machine), (ended, database_after, machine_after) = used
    result = {
        "clients": len(found),
        "rate": round(len(times) / MEASURED, 1),
        **middle_and_high([took for _, took in times]),
        "kinds": {
            kind: middle_and_high([took for workload, took in times if workload == kind])
            for kind in sorted({workload for workload, _ in times})
        },
        "slowest_client": min(len(each["times"]) for each in found),
        "retries": sum(each["retries"] for each in found),
        "next_id": max(each["next_id"] for each in found),
        "added": [sum(column) for column in zip(*(each["added"] for each in found), strict=True)],
    }
    if database is not None and database_after is not None:
        result["database_processors"] = round((database_after - database) / (ended - began), 2)
    if machine and machine_after:
        busy, there = (after - before for before, after in zip(machine, machine_after, strict=True))
        result["machine_busy"] = round(busy / there, 3)
    return result
