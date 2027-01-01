"""What a system has to offer to be measured, and helpers for the adapters in bench/systems/."""

import json
import os
import signal
import subprocess
import sys
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from itertools import islice
from pathlib import Path

from .workloads import WORKLOADS

CYPHER = {workload.id: workload.cypher for workload in WORKLOADS}
COUNT_PEOPLE, COUNT_KNOWS = CYPHER["load"].split("; ")
DU = "debian:bookworm-slim@sha256:8fc23199a66929a35c183c2592c022cd5a99f07fd512fc0e1b9cee4b7329fe2c"
CPUS, MEMORY = "2", "4g"  # the same limits for every system
WHOLE = 50_000  # with more people than this, in_parts() may be used to check the totals
KILLED = 137  # how a process ends that needs more memory than its container may use
NOT_MADE = 125  # how `docker run` ends if there is no container, mostly without an image
PAUSES = (10, 30, 60)  # seconds before each new try
OUT_OF_MEMORY = "It was stopped because it needed more than 4 GB of memory."
# Marks the containers of one run, so that runs side by side do not remove each other's.
LABEL = os.environ.setdefault("BENCH_LABEL", f"graph-survey-bench-{os.getpid()}")


class Unsupported(Exception):
    """The system cannot do this. The message says why, for readers of the report."""


class Retry(Exception):
    """A write was refused because of another one, and the client is expected to try again."""


def in_parts(people: int, ask: Callable[[int, int], list], size: int = 5_000) -> list[int]:
    """Counts and sums that are asked for some ids at a time, for systems that stop a query over
    all relationships of a large graph. The people that a run adds get ids that are up to
    15,000 higher, and the test with many clients adds more."""
    parts = [ask(low, low + size) for low in range(1, people * 5 // 4 + 15_000, size)]
    return [sum(part[0] for part in parts), sum(part[1] or 0 for part in parts)]


def in_portions(rows: Iterable, size: int = 1_000_000) -> Iterator[list]:
    """For loaders that need more memory the more they are given at once. The medium graph is one
    portion, so only the large one is loaded in several."""
    rows = iter(rows)
    while portion := list(islice(rows, size)):
        yield portion


def split(knows: Path, folder: Path) -> Path:
    """The folder with the relationships in files of one portion each, knows-00.csv and so on."""
    with knows.open() as source:
        header = source.readline()
        for number, rows in enumerate(in_portions(source)):
            (folder / f"knows-{number:02}.csv").write_text(header + "".join(rows))
    return folder


class Client(ABC):
    """One connection. Several clients can be in use at once, each in its own thread."""

    @abstractmethod
    def totals(self) -> list[int]:
        """People, the sum of their ages, relationships, and the sum of their years."""

    @abstractmethod
    def lookup(self, id: int) -> list:
        """Name, age and city."""

    @abstractmethod
    def within(self, id: int, steps: int) -> list[int]:
        """How many other people can be reached in at most `steps` steps, and their ids' sum."""

    @abstractmethod
    def by_city(self, low: int, high: int) -> list[list]:
        """City, people and total age, sorted by city, for low <= age < high."""

    @abstractmethod
    def distance(self, source: int, target: int) -> int | None:
        """The fewest steps from one person to the other, or None."""

    @abstractmethod
    def write_one(self, row: dict) -> None:
        """Adds one person who knows row["friend"], in its own transaction."""

    @abstractmethod
    def write_many(self, rows: list[dict]) -> None:
        """Adds these people in one transaction."""

    def nearest(self, vector: list[int], width: int) -> list[int]:
        """The ids of the ten people whose vectors point most nearly the same way, by the index.
        `width` is how many candidates the index looks at, in the way this system sets that."""
        raise Unsupported("Vector search was not tried.")

    def nearest_known(self, vector: list[int], width: int) -> list:
        """The same ten ids as a list, how many different people they know, and those ids' sum."""
        raise Unsupported("Vector search was not tried.")

    def known_nearest(self, id: int, vector: list[int]) -> list[int]:
        """The ids of the ten nearest among those whom this person reaches in at most two steps.
        This has to be exact, so every one of them is compared."""
        raise Unsupported("Vector search was not tried.")

    def pokec(self, id: str, given: dict) -> list[list]:
        """The answer to the question with this id in bench/pokec.py, as rows in any order."""
        raise Unsupported("The questions about Pokec were not tried.")

    def pokec_proof(self, id: str) -> list[int]:
        """What to count before and after a write, as in bench/pokec.py."""
        raise Unsupported("The questions about Pokec were not tried.")

    def close(self) -> None:  # noqa: B027
        pass


class System(ABC):
    name: str
    version: str
    kind: str  # "server" or "embedded"
    client: str  # how requests are sent, e.g. "Bolt, neo4j 6.4.1 for Python"
    loader: str  # how the files are loaded
    defaults: str  # what a confirmed write survives with the default settings
    synced: str  # how every commit is made to reach the disk, or why it cannot
    sync: str  # "default", "option" or "none": whether that can be done

    width = 0  # how widely its vector index searches by default, if it was tried
    narrowest = 10  # the first width to try, or 1 if a width counts lists of people
    vectors = ""  # the settings of that index

    note = ""  # what else a reader has to know to understand the times

    def convert(self, people: Path, knows: Path, folder: Path) -> tuple[Path, Path]:
        """Rewrites the files the way the loader wants them. This is not timed."""
        return people, knows

    def convert_vectors(self, vectors: Path, folder: Path) -> None:  # noqa: B027
        """Rewrites the vectors, if the loader wants them in a file. Called after convert(), and
        not timed. Line n of the file is the vector of the person with the id n."""

    def add_vectors(self, vectors: Path) -> None:
        """Called after load(). Afterwards every person has a vector and the index is complete."""
        raise Unsupported("Vector search was not tried.")

    def allow_long_answers(self) -> None:  # noqa: B027
        """Raises documented limits on the rows or the time of one answer, if they are lower than
        ours. Called once before the questions of bench/pokec.py, which can have many rows."""

    def prepare_writes(self) -> None:  # noqa: B027
        """Called once before the writes of bench/pokec.py, and not timed. A system with a fixed
        schema creates here what those writes need, such as a table for guests."""

    @abstractmethod
    def running(self, folder: Path, synced: bool):
        """A context manager that starts the system with an empty database in `folder`. With
        `synced`, every commit reaches the disk before it is confirmed. That is only asked for if
        `sync` is "option". What the context manager gives is ignored."""

    @abstractmethod
    def load(self, people: Path, knows: Path) -> None:
        """Loads both files and creates an index on the id. Afterwards, queries can run."""

    @abstractmethod
    def connect(self) -> Client:
        """A new connection."""

    # An official compiled part of the client library, used when many clients ask at once.
    faster_client = ""

    def allow(self, clients: int) -> None:  # noqa: B027
        """Raises documented limits on connections or waiting requests, if they are lower."""

    def copy_for_a_process(self) -> tuple[type, dict]:
        """What another process needs to reach the same database: addresses, names and settings,
        but no connections."""
        plain = str | int | float | tuple | Path | None
        return type(self), {k: v for k, v in vars(self).items() if isinstance(v, plain)}

    def reconnect(self) -> None:  # noqa: B027
        """Opens what connect() shares between clients, such as a driver. Called after the
        database was loaded, and in every new process."""

    def reason(self, error: Exception) -> str:
        """What went wrong, for readers of the report. A server that is gone matters more than the
        lost connection that the client noticed."""
        text = f"{type(error).__name__}: {error}"[:1000]
        if str(error) == OUT_OF_MEMORY:
            return OUT_OF_MEMORY
        if self.kind == "server":
            time.sleep(1)  # until Docker has noticed too
            return stopped() or text
        return text

    @contextmanager
    def many_clients(self):
        """Gives the function that each of several threads calls for its own client."""
        yield self.connect

    @abstractmethod
    def disk(self) -> int:
        """The bytes that the database takes on disk."""


class Turns(Client):
    """For libraries that allow one connection, used by one thread. Several threads take turns on
    it, as they would have to in a real program. The time spent waiting counts."""

    def __init__(self, open_client: Callable[[], Client]):
        self.thread = ThreadPoolExecutor(1)
        self.client = self.thread.submit(open_client).result()

    def ask(self, method: str, *arguments):
        return self.thread.submit(getattr(self.client, method), *arguments).result()

    def totals(self):
        return self.ask("totals")

    def lookup(self, id):
        return self.ask("lookup", id)

    def within(self, id, steps):
        return self.ask("within", id, steps)

    def by_city(self, low, high):
        return self.ask("by_city", low, high)

    def distance(self, source, target):
        return self.ask("distance", source, target)

    def write_one(self, row):
        self.ask("write_one", row)

    def write_many(self, rows):
        self.ask("write_many", rows)


class CypherClient(Client):
    """For systems that understand the reference wording. Override what differs."""

    TEXT = CYPHER
    # The same for the questions about Pokec. Instead of a text, Unsupported("why") is possible.
    POKEC: dict[str, str | Unsupported] = {}
    POKEC_PROOFS: dict[str, str] = {}

    @abstractmethod
    def rows(self, query: str, **parameters) -> list[list]:
        pass

    def pokec(self, id, given):
        from . import pokec  # it needs this module itself

        query = self.POKEC.get(id, pokec.CYPHER[id])
        if isinstance(query, Unsupported):
            raise query
        return self.rows(query, **given)

    def pokec_proof(self, id):
        from . import pokec

        if isinstance(query := self.POKEC.get(id), Unsupported):
            raise query
        return self.rows(self.POKEC_PROOFS.get(id, pokec.PROOFS[id]))[0]

    def totals(self) -> list[int]:
        return [*self.rows(COUNT_PEOPLE)[0], *self.rows(COUNT_KNOWS)[0]]

    def lookup(self, id: int) -> list:
        [row] = self.rows(self.TEXT["lookup"], id=id)
        return row

    def within(self, id: int, steps: int) -> list[int]:
        [[count, total]] = self.rows(self.TEXT[f"steps_{steps}"], id=id)
        return [count, total or 0]

    def by_city(self, low: int, high: int) -> list[list]:
        return self.rows(self.TEXT["aggregate"], low=low, high=high)

    def distance(self, source: int, target: int) -> int | None:
        found = self.rows(self.TEXT["shortest_path"], source=source, target=target)
        return found[0][0] if found else None

    def write_one(self, row: dict) -> None:
        self.rows(self.TEXT["write_single"], row=row)

    def write_many(self, rows: list[dict]) -> None:
        self.rows(self.TEXT["write_batch"], rows=rows)


def numbers(value):
    """An answer with the ids as numbers again, from a system that keeps an id as text."""
    if isinstance(value, list):
        return [numbers(part) for part in value]
    return int(value) if isinstance(value, str) and value.isdecimal() else value


class Failed(RuntimeError):
    """A program ended with this exit code."""

    def __init__(self, message: str, code: int):
        super().__init__(message)
        self.code = code


def run(*command: object, **options) -> str:
    """Runs a program and gives its output. Its error text is in the exception."""
    done = subprocess.run([*map(str, command)], capture_output=True, text=True, **options)
    if done.returncode:
        said = (done.stderr or done.stdout).strip()[-2000:]
        raise Failed(f"{command[0]}: {said}", done.returncode)
    return done.stdout


def docker(*arguments: object) -> str:
    """Runs a Docker command. Tries again if the container could not even be made, which is mostly
    because the image could not be downloaded just then."""
    for pause in PAUSES:
        try:
            return run("docker", *arguments)
        except Failed as failed:
            if failed.code != NOT_MADE:
                raise
            print(f"Trying again in {pause} seconds: {failed}", file=sys.stderr)
            time.sleep(pause)
    return run("docker", *arguments)


def port_of(container: str, port: int) -> int:
    return int(docker("port", container, port).split()[0].rsplit(":", 1)[1])


@contextmanager
def container(
    image: str, *options: str, ports: tuple[int, ...] = (), command=(), memory: str = MEMORY
) -> Iterator[str]:
    """A throwaway container with the benchmark's limits. Gives its id."""
    publish = [option for port in ports for option in ("-p", f"127.0.0.1::{port}")]
    limits = ["--cpus", CPUS, "--memory", memory, "--memory-swap", memory, "--label", LABEL]
    name = docker("run", "-d", *limits, *publish, *options, image, *command).strip()
    try:
        yield name
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)


def stopped() -> str:
    """Why a server of this run is no longer there, or nothing if it is. Linux can also stop only
    one of its processes for using too much memory, and the others go on."""
    for name in docker("ps", "-aq", "--filter", f"label={LABEL}").split():
        state = json.loads(docker("inspect", "--format", "{{json .State}}", name))
        if state["OOMKilled"] or (not state["Running"] and state["ExitCode"] == KILLED):
            return OUT_OF_MEMORY
        if not state["Running"]:
            return f"The server stopped with exit code {state['ExitCode']}."
    return ""


def ended(process: subprocess.Popen, name: str) -> RuntimeError:
    """Why a program that an embedded system runs beside ours is gone. Nothing but Linux kills it,
    and only for using too much memory."""
    code = process.wait()
    return RuntimeError(
        OUT_OF_MEMORY if code == -signal.SIGKILL else f"{name} ended with code {code}"
    )


def with_header(source: Path, target: Path, header: str) -> Path:
    """A copy of a CSV file with another first line."""
    with source.open("rb") as old, target.open("wb") as new:
        old.readline()
        new.write(header.encode() + b"\n")
        while block := old.read(2**20):
            new.write(block)
    target.chmod(0o644)
    return target


def rows_of(vectors: Path, count: int) -> Iterator[list[dict]]:
    """People's ids and vectors, this many at a time."""
    rows = []
    with vectors.open() as file:
        for id, line in enumerate(file, 1):
            rows.append({"id": id, "vector": [float(part) for part in line.split(",")]})
            if len(rows) == count:
                yield rows
                rows = []
    if rows:
        yield rows


def folder_size(folder: Path) -> int:
    return sum(file.stat().st_blocks * 512 for file in folder.rglob("*") if file.is_file())


def size_inside(container: str, path: str) -> int:
    """Bytes on disk of a folder in a container that has `du`."""
    return int(docker("exec", container, "du", "-sk", path).split()[0]) * 1024


def size_beside(container: str, path: str) -> int:
    """The same for a volume of a container that has no `du`."""
    found = docker("run", "--rm", "--volumes-from", f"{container}:ro", DU, "du", "-sk", path)
    return int(found.split()[0]) * 1024


def processor_seconds() -> float | None:
    """Processor time that the benchmark's containers have used so far. For an embedded system this
    is the container that this program itself runs in. None where Linux does not show it."""
    control = Path("/sys/fs/cgroup")
    if Path("/.dockerenv").exists():
        files = [control / "cpu.stat"]
    else:
        names = docker("ps", "-q", "--no-trunc", "--filter", f"label={LABEL}").split()
        files = [control / f"system.slice/docker-{name}.scope/cpu.stat" for name in names]
    if not files or not all(file.exists() for file in files):
        return None
    stats = [dict(line.split() for line in file.read_text().splitlines()) for file in files]
    return sum(int(stat["usage_usec"]) for stat in stats) / 1e6


def memory_used() -> int:
    """Bytes in use by the benchmark's containers, without file caches that can be dropped. For an
    embedded system this is the container that this program itself runs in."""
    own = Path("/sys/fs/cgroup/memory.current")
    if Path("/.dockerenv").exists():
        stat = dict(line.split() for line in own.with_name("memory.stat").read_text().splitlines())
        return int(own.read_text()) - int(stat["inactive_file"])
    names = docker("ps", "-q", "--filter", f"label={LABEL}").split()
    units = {"B": 1, "KiB": 2**10, "MiB": 2**20, "GiB": 2**30}
    total = 0
    for line in docker("stats", "--no-stream", "--format", "{{.MemUsage}}", *names).splitlines():
        used = line.split("/")[0].strip()
        unit = next(u for u in ("KiB", "MiB", "GiB", "B") if used.endswith(u))
        total += int(float(used.removesuffix(unit)) * units[unit])
    return total
