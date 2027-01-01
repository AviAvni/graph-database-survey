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

from bench.system import (
    Client,
    Retry,
    System,
    Unsupported,
    container,
    docker,
    port_of,
    size_inside,
)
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


# The questions about Pokec. $id, $source and $target arrive as the rows after "given".
ONE = "given $id: integer; match $a isa person, has id == $id; "
TWO = (
    "given $source: integer, $target: integer; "
    "match $a isa person, has id == $source; $b isa person, has id == $target; "
)
DETAILS = "has id $n, has name $name, has age $age, has city $city"
COLUMNS = ("n", "name", "age", "city")
# A pattern may match one relation twice, which the question does not allow. These pairs are the
# relationships of a path that could be the same one.
APART = {1: (), 2: (), 3: ((1, 3),), 4: ((1, 3), (2, 4), (1, 4))}


def apart(pairs: tuple) -> str:
    return "".join(f"not {{ $e{one} is $e{other}; }}; " for one, other in pairs)


def trail(steps: int) -> str:
    """A path of exactly this many steps from $a, whose relationships have names."""
    nodes = ["$a", *(f"$m{i}" for i in range(1, steps)), "$b"]
    return "".join(
        f"$e{i + 1} isa knows (source: {nodes[i]}, target: {nodes[i + 1]}); " for i in range(steps)
    )


def exactly(steps: int, adults: bool) -> str:
    # The age is asked for in a later step, so that the path is followed from the person.
    only = "match $b has age $age; $age >= 18; " if adults else ""
    return f"{ONE}{trail(steps)}{apart(APART[steps])}{only}match $b has id $n; select $n; distinct;"


def up_to(steps: int, adults: bool, details: bool) -> str:
    paths = " or ".join(f"{{ {chain(i)} }}" for i in range(1, steps + 1))
    only = "$b has age $years; $years >= 18; " if adults else ""
    wanted = DETAILS if details else "has id $n"
    # "reduce" keeps each person once, as in within().
    return f"{ONE}{paths}; {only}reduce $paths = count groupby $b; match $b {wanted};"


def shortest(limit: int, adults: bool) -> str:
    """One request for a path of at most `limit` steps: the recursive function finds the number
    of steps, and the branch for that number then matches the people on such a path."""
    check = "$y has age $g; $g >= 18; " if adults else ""
    ends = "$a has age $first; $first >= 18; $b has age $last; $last >= 18; " if adults else ""
    branches = []
    for steps in range(1, limit + 1):
        ids = [
            f"let $p{i} = $i{steps}_{i}; $m{steps}_{i} has id $i{steps}_{i}; "
            for i in range(1, steps)
        ]
        if adults:
            ids += [
                f"$m{steps}_{i} has age $g{steps}_{i}; $g{steps}_{i} >= 18; "
                for i in range(1, steps)
            ]
        ids += [f"let $p{i} = -1; " for i in range(steps, limit)]
        branches.append(f"{{ $steps == {steps}; {chain(steps)} {''.join(ids)}}}")
    return f"""with fun walk($from: person, $max: integer) -> {{ person, integer }}:
  match
    {{ knows (source: $from, target: $y); {check}let $d = 1; }} or
    {{ let $z, $e in walk($from, $max); $e < $max; knows (source: $z, target: $y);
      {check}let $d = $e + 1; }};
  return {{ $y, $d }};
{TWO}{ends}
  {{ knows (source: $a, target: $b); let $d = 1; }} or
  {{ let $p, $e in walk($a, {limit - 1}); knows (source: $p, target: $b); let $d = $e + 1; }};
reduce $steps = min($d) groupby $a, $b;
match {" or ".join(branches)};
limit 1;
"""


MUTUAL = (
    "$one isa knows (source: $a, target: $m), has since $out; "
    "$two isa knows (source: $m, target: $a), has since $back; $m has id $n; "
    "select $out, $n, $back;"
)
AGES = "match $p isa person, has age $age; "
POKEC = {
    "person": (f"{ONE}$a {DETAILS}; select $n, $name, $age, $city;", COLUMNS),
    "person_later": (
        f"given $id: integer; match $a isa person, {DETAILS}; match $n == $id;",
        COLUMNS,
    ),
    "any_friend": (f"{ONE}knows (source: $a, target: $b); $b {DETAILS}; limit 1;", COLUMNS),
    "ages": (f"{AGES}reduce $count = count groupby $age;", ("age", "count")),
    "ages_adults": (f"{AGES}$age >= 18; reduce $count = count groupby $age;", ("age", "count")),
    "ages_distinct": (f"{AGES}reduce $x = count groupby $age; reduce $count = count;", ("count",)),
    # Whatever has an id, as the question names no label.
    "count": (
        "match $n has id $id; try { $n has age $age; }; "
        "reduce $nodes = count($n), $ages = count($age);",
        ("nodes", "ages"),
    ),
    "age_range": (
        f"{AGES}reduce $low = min($age), $high = max($age), $mean = mean($age);",
        ("low", "high", "mean"),
    ),
    **{f"exact_{steps}": (exactly(steps, False), ("n",)) for steps in APART},
    **{f"exact_{steps}_adults": (exactly(steps, True), ("n",)) for steps in APART},
    "up_to_2": (up_to(2, False, False), ("n",)),
    "up_to_2_adults": (up_to(2, True, False), ("n",)),
    "up_to_2_details": (up_to(2, False, True), COLUMNS),
    "up_to_2_adults_details": (up_to(2, True, True), COLUMNS),
    "up_to_3_adults_details": (up_to(3, True, True), COLUMNS),
    "up_to_4_adults_details": (up_to(4, True, True), COLUMNS),
    "mutual": (f"{ONE}{MUTUAL}", ("out", "n", "back")),
    # The fourth relationship runs from $f to the end of the path.
    "pattern": (
        f"{ONE}{trail(3)}$e4 isa knows (source: $f, target: $b); "
        f"{apart(((1, 3), (1, 4), (2, 4), (3, 4)))}$f {DETAILS}; limit 1;",
        COLUMNS,
    ),
    # Where the two know each other directly, $m is the target itself.
    "all_paths": (
        f"{TWO}{{ knows (source: $a, target: $b); $m is $b; }} or "
        "{ not { knows (source: $a, target: $b); }; "
        "knows (source: $a, target: $m); knows (source: $m, target: $b); }; "
        "$m has id $n; select $n;",
        ("n",),
    ),
}
# What the writes need in the schema, besides what loading needs.
MORE_SCHEMA = """define
attribute extra value integer;
entity guest, owns id @key, owns extra;
relation visits, relates source, relates target;
relation calls, relates source, relates target;
person owns extra, plays visits:source, plays visits:target, plays calls:source,
  plays calls:target;
"""
CONNECT = TWO + "insert $e isa {} (source: $a, target: $b);"
WRITES = {
    "add_person": "given $id: integer; insert $g isa guest, has id == $id; "
    "match $g has id $n; select $n;",
    "add_friend": CONNECT.format("visits")
    + " match $e isa! $kind; $a has id $from; $b has id $to; select $from, $kind, $to;",
    "add_friend_only": CONNECT.format("calls"),
    "change": f"{ONE}insert $a has extra -1;",
    "change_any": "given $id: integer; match $n has id == $id; insert $n has extra -1;",
}
ANSWERS = {"add_person": ("n",), "add_friend": ("from", "kind", "to")}
PAIRS = (
    "match $e isa {} (source: $a, target: $b); $a has id $x; $b has id $y; "
    "reduce $count = count, $from = sum($x), $to = sum($y);",
    ("count", "from", "to"),
)
CHANGED = (
    "match $p isa person, has id $id, has extra == -1; reduce $count = count, $sum = sum($id);",
    ("count", "sum"),
)
PROOFS = {
    "add_person": (
        "match $g isa guest, has id $id; reduce $count = count, $sum = sum($id);",
        ("count", "sum"),
    ),
    "add_friend": (PAIRS[0].format("visits"), PAIRS[1]),
    "add_friend_only": (PAIRS[0].format("calls"), PAIRS[1]),
    "change": CHANGED,
    "change_any": CHANGED,
}
NO_BARE_NODE = "Every instance has a type, so there is no node without one."
ONE_TYPE = "An instance has exactly one type, and this needs a node with seven labels."
UNSUPPORTED = {
    "add_empty": NO_BARE_NODE,
    "add_pattern": NO_BARE_NODE,
    "add_big": ONE_TYPE,
    "add_100_big": ONE_TYPE,
}


def value(concept):
    """A reduction over no rows, such as a minimum, has no concept."""
    if concept is None:
        return None
    return concept.get_label() if concept.is_type() else concept.try_get_value()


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

    def write(self, query: str, rows: list[dict], names: tuple[str, ...] = ()) -> list[list]:
        """One transaction. Gives these columns of the answer."""
        try:
            with self.driver.transaction("people", TransactionType.WRITE) as transaction:
                answer = transaction.query(query, given_rows=rows).resolve()
                found = []
                if names:
                    rows = answer.as_concept_rows()
                    found = [[value(row.get(name)) for name in names] for row in rows]
                transaction.commit()
                return found
        except TypeDBDriverException as error:
            if "isolation" in str(error).lower():
                raise Retry(str(error)) from None
            raise

    def write_one(self, row: dict) -> None:
        self.write(ADD, [row])

    def write_many(self, rows: list[dict]) -> None:
        self.write(ADD, rows)

    def pokec(self, id, given):
        if id in UNSUPPORTED:
            raise Unsupported(UNSUPPORTED[id])
        if id in WRITES:
            return self.write(WRITES[id], [given], ANSWERS.get(id, ()))
        if id in ("path", "path_adults"):
            # As in distance(), with a higher limit until a path is found. 15 steps are the most.
            for limit in (*LIMITS[:-1], 15):
                query = shortest(limit, id == "path_adults")
                between = [f"p{i}" for i in range(1, limit)]
                if found := self.read(query, tuple(between), **given):
                    middle = [person for person in found[0] if person != -1]
                    return [[[given["source"], *middle, given["target"]]]]
            return []
        found = self.read(*POKEC[id], **given)
        if id == "all_paths":
            source, target = given["source"], given["target"]
            return [[[source, target] if n == target else [source, n, target]] for [n] in found]
        return found

    def pokec_proof(self, id):
        if id in UNSUPPORTED:
            raise Unsupported(UNSUPPORTED[id])
        return self.read(*PROOFS[id])[0]

    def close(self) -> None:
        self.driver.close()


class TypeDB(System):
    name = "TypeDB"
    version = "3.15.0"
    kind = "server"
    client = "gRPC, typedb-driver 3.15.0 for Python"
    loader = (
        "typedb loader 3.15.0, with four parallel batches. Rows of a batch that conflicted with "
        "another are loaded again"
    )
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
        self.load_file("people", "people.csv", "--create-db", "--schema-file", "/files/schema.tql")
        self.load_file("knows", "knows.csv")

    def load_file(self, query: str, name: str, *extra: str):
        """Batches that run side by side can conflict where they reach the same person. The loader
        writes the rows of a refused batch to a file, and that file is loaded next."""
        data = f"/files/{name}"
        for attempt in range(20):
            output = f"/tmp/loader-{query}-{attempt}"
            docker(
                "exec", self.box, "/loader/typedb", "loader", "--address", "127.0.0.1:1729",
                "--username", LOGIN[0], "--password", LOGIN[1], "--tls-disabled",
                "--database", "people", "--query", f"/files/{query}.tql", "--data", data,
                "--header", "true", "--parallel-batches", "4", "--no-checkpoint",
                "--output-dir", output, *extra,
            )  # fmt: skip
            data = f"{output}/rejects.csv"
            extra = ()
            if docker("exec", self.box, "sh", "-c", f"ls {output}").find("rejects.csv") < 0:
                return
        reasons = docker("exec", self.box, "tail", "-n", "20", f"{output}/rejects.log")
        raise RuntimeError(f"rows are still refused after 20 rounds: {reasons}")

    def prepare_writes(self):
        main = self.connect()
        with main.driver.transaction("people", TransactionType.SCHEMA) as transaction:
            transaction.query(MORE_SCHEMA).resolve()
            transaction.commit()
        main.close()

    def connect(self):
        return Connection(self.port)

    def disk(self):
        return size_inside(self.box, "/var/lib/typedb/data")


SYSTEM = TypeDB
