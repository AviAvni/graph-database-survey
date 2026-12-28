# /// script
# requires-python = ">=3.12"
# dependencies = ["typedb-driver==3.15.0"]
# ///
"""TypeDB. People are entities with an @key id, relationships are relations."""

import platform
import tarfile
from contextlib import contextmanager

from typedb.driver import (
    Credentials,
    DriverOptions,
    DriverTlsConfig,
    TransactionType,
    TypeDBDriverException,
)
from typedb.driver import TypeDB as Driver

from bench.system import Client, Retry, System, container, docker, port_of, size_inside
from probes.common import download, wait_until

VERSION = "3.15.0"
IMAGE = (
    "typedb/typedb:3.15.0@sha256:c6fd4a9bccad92cad65fc15cbc2e117319c980dc34dadaaf0805c6babe15fe2d"
)
# TypeDB Loader is released next to the server. It runs inside the server's container.
LOADERS = {
    "x86_64": ("x86_64", "1cbf85930ac3f559121d8d28115262a0132df2175f07db8d9d1e2841714b70e3"),
    "arm64": ("arm64", "0d91419179d96f26b6466c3015dad002e64352e0ccda965b6ef6b143fef26999"),
    "aarch64": ("arm64", "0d91419179d96f26b6466c3015dad002e64352e0ccda965b6ef6b143fef26999"),
}
LOGIN = ("admin", "password")
LIMITS = (4, 8, 16)  # steps of a shortest path, raised until one is found

SCHEMA = """define
attribute id value integer;
attribute name value string;
attribute age value integer;
attribute city value string;
attribute since value integer;
entity person, owns id @key, owns name, owns age, owns city, plays knows:source, plays knows:target;
relation knows, relates source, relates target, owns since;

# Everyone at the end of a walk of at most $max steps, with its number of steps.
fun walk($from: person, $max: integer) -> { person, integer }:
  match
    { knows (source: $from, target: $y); let $d = 1; } or
    { let $z, $e in walk($from, $max); $e < $max; knows (source: $z, target: $y);
      let $d = $e + 1; };
  return { $y, $d };
"""
# The smallest number of steps from $a to $b, if it is at most $before + 1. The walk stops one step
# short, and the last relationship is matched from $b.
DISTANCE = """given $source: integer, $target: integer, $before: integer;
match $a isa person, has id == $source; $b isa person, has id == $target;
  { $a is $b; let $d = 0; } or
  { knows (source: $a, target: $b); let $d = 1; } or
  { let $p, $e in walk($a, $before); knows (source: $p, target: $b); let $d = $e + 1; };
reduce $steps = min($d);
"""
# The variables after "given" are the columns of the files, and the parameters of the writes.
INSERT_PEOPLE = """given $id: integer, $name: string, $age: integer, $city: string;
insert $p isa person, has id == $id, has name == $name, has age == $age, has city == $city;
"""
INSERT_KNOWS = """given $source: integer, $target: integer, $since: integer;
match $a isa person, has id == $source; $b isa person, has id == $target;
insert knows (source: $a, target: $b), has since == $since;
"""
ADD = """given $id: integer, $name: string, $age: integer, $city: string, $friend: integer,
  $since: integer;
match $f isa person, has id == $friend;
insert $p isa person, has id == $id, has name == $name, has age == $age, has city == $city;
  knows (source: $p, target: $f), has since == $since;
"""


def chain(steps: int) -> str:
    """A path of exactly this many steps from $a to $b."""
    nodes = ["$a", *(f"$m{steps}_{i}" for i in range(1, steps)), "$b"]
    pairs = zip(nodes, nodes[1:], strict=False)
    return " ".join(f"knows (source: {x}, target: {y});" for x, y in pairs)


def within(steps: int) -> str:
    paths = chain(1)
    if steps > 1:
        paths = " or ".join(f"{{ {chain(i)} }}" for i in range(1, steps + 1)) + ";"
    # "groupby" keeps each person once. "select $b; distinct;" after "or" kept some twice.
    return (
        f"given $start: integer; match $a isa person, has id == $start; {paths} "
        "not { $b is $a; }; $b has id $id; "
        "reduce $paths = count groupby $id; reduce $count = count, $sum = sum($id);"
    )


def value(concept):
    """A reduction over no rows, such as a minimum, has no concept."""
    return None if concept is None else concept.try_get_value()


class Connection(Client):
    def __init__(self, port: int):
        options = DriverOptions(DriverTlsConfig.disabled())
        self.driver = Driver.driver(f"127.0.0.1:{port}", Credentials(*LOGIN), options)

    def read(self, query: str, names: tuple[str, ...], **given) -> list[list]:
        with self.driver.transaction("people", TransactionType.READ) as transaction:
            answer = transaction.query(query, given_rows=[given] if given else None).resolve()
            return [[value(row.get(name)) for name in names] for row in answer.as_concept_rows()]

    def totals(self) -> list[int]:
        found = []
        for pattern in ("$x isa person, has age $v;", "$x isa knows, has since $v;"):
            query = f"match {pattern} reduce $count = count, $sum = sum($v);"
            found += self.read(query, ("count", "sum"))[0]
        return found

    def lookup(self, id: int) -> list:
        [row] = self.read(
            "given $start: integer; match $p isa person, has id == $start, has name $name, "
            "has age $age, has city $city; select $name, $age, $city;",
            ("name", "age", "city"),
            start=id,
        )
        return row

    def within(self, id: int, steps: int) -> list[int]:
        return self.read(within(steps), ("count", "sum"), start=id)[0]

    def by_city(self, low: int, high: int) -> list[list]:
        return self.read(
            "given $low: integer, $high: integer; match $p isa person, has age $age, "
            "has city $city; $age >= $low; $age < $high; "
            "reduce $count = count, $sum = sum($age) groupby $city; sort $city;",
            ("city", "count", "sum"),
            low=low,
            high=high,
        )

    def distance(self, source: int, target: int) -> int | None:
        for limit in LIMITS:
            given = {"source": source, "target": target, "before": limit - 1}
            [[steps]] = self.read(DISTANCE, ("steps",), **given)
            if steps is not None:
                return steps
        return None

    def write(self, query: str, rows: list[dict]) -> None:
        try:
            with self.driver.transaction("people", TransactionType.WRITE) as transaction:
                transaction.query(query, given_rows=rows).resolve()
                transaction.commit()
        except TypeDBDriverException as error:
            if "isolation" in str(error).lower():
                raise Retry(str(error)) from None
            raise

    def write_one(self, row: dict) -> None:
        self.write(ADD, [row])

    def write_many(self, rows: list[dict]) -> None:
        self.write(ADD, rows)

    def close(self) -> None:
        self.driver.close()


class TypeDB(System):
    name = "TypeDB"
    version = "3.15.0"
    kind = "server"
    client = "gRPC, typedb-driver 3.15.0 for Python"
    loader = "typedb loader 3.15.0, with four parallel batches"
    defaults = "Every commit reaches the disk before it is confirmed."
    sync = "default"
    synced = "Every commit waits for the disk, which is fixed in the source."
    note = (
        "Queries are in TypeQL. Shortest paths use a recursive function of ours, because TypeQL "
        "has none built in. It looks at most 16 steps far: the client asks with a limit of 4, "
        "then 8, then 16."
    )

    def convert(self, people, knows, folder):
        """The loader reads the files as they are. It needs the schema and its two queries."""
        folder.chmod(0o755)
        self.files = folder
        texts = {"schema.tql": SCHEMA, "people.tql": INSERT_PEOPLE, "knows.tql": INSERT_KNOWS}
        texts |= {"people.csv": people.read_text(), "knows.csv": knows.read_text()}
        for name, text in texts.items():
            (folder / name).write_text(text)
            (folder / name).chmod(0o644)
        return folder / "people.csv", folder / "knows.csv"

    @contextmanager
    def running(self, folder, synced):
        arch, checksum = LOADERS[platform.machine()]
        name = f"typedb-loader-linux-{arch}"
        address = f"https://repo.typedb.com/public/public-release/raw/names/{name}/versions"
        packed = download(f"{address}/{VERSION}/{name}-{VERSION}.tar.gz", checksum)
        with tarfile.open(packed) as archive:
            archive.extractall(packed.parent, filter="data")
        program = packed.parent / f"{name}-{VERSION}"
        packed.parent.chmod(0o755)
        options = ["-v", f"{self.files}:/files:ro", "-v", f"{program}:/loader:ro"]
        quiet = (
            "--diagnostics.reporting.metrics=false",
            "--diagnostics.reporting.errors=false",
        )
        with container(IMAGE, *options, ports=(1729,), command=quiet) as self.box:
            self.port = port_of(self.box, 1729)
            wait_until(lambda: Connection(self.port).close() is None, 90)
            yield

    def load(self, people, knows):
        for data, extra in (
            (people, ["--create-db", "--schema-file", "/files/schema.tql"]),
            (knows, []),
        ):
            docker(
                "exec", self.box, "/loader/typedb", "loader", "--address", "127.0.0.1:1729",
                "--username", LOGIN[0], "--password", LOGIN[1], "--tls-disabled",
                "--database", "people", "--query", f"/files/{data.stem}.tql",
                "--data", f"/files/{data.name}", "--header", "true", "--parallel-batches", "4",
                "--stop-on-error", "--no-checkpoint", "--output-dir", "/tmp/loader", *extra,
            )  # fmt: skip

    def connect(self):
        return Connection(self.port)

    def disk(self):
        return size_inside(self.box, "/var/lib/typedb/data")


SYSTEM = TypeDB
