# /// script
# requires-python = ">=3.12"
# dependencies = ["surrealdb==3.0.0"]
# ///
"""SurrealDB. People are records person:<id> and relationships are graph edges."""

import tempfile
from contextlib import contextmanager
from itertools import islice
from pathlib import Path

from surrealdb import RecordID, ServerError, Surreal

from bench.system import (
    Client,
    Retry,
    System,
    Unsupported,
    container,
    docker,
    folder_size,
    port_of,
    rows_of,
)
from probes.common import wait_until

IMAGE = (
    "surrealdb/surrealdb:v4.0.2"
    "@sha256:78f3d9b702c9c5b4d8b3906d53b9936c641d20c6427a1414978deda5523f47a6"
)
LOGIN = {"username": "root", "password": "secret"}
BATCH = 1000  # records in one INSERT of the imported file
PERSON = '{{id:{},name:"{}",age:{},city:"{}"}}'
KNOWS = "{{in:person:{},out:person:{},since:{}}}"

WITHIN = (
    "{{ LET $found = $start.{{1..{}+collect}}->knows->person; "
    "LET $others = $found[WHERE $this != $start]; "
    "RETURN [array::len($others), math::sum($others.map(|$p| record::id($p)))] }}"
)
# <|10,ef|> searches the HNSW index, and ef is how many candidates it looks at.
NEAR = "SELECT VALUE id FROM person WHERE vector <|10,{}|> $vector"
NEAREST_KNOWN = (
    "{{ LET $near = (" + NEAR + "); "
    "LET $known = $near.map(|$p| $p->knows->person).flatten().distinct(); "
    "RETURN [$near.map(|$p| record::id($p)), array::len($known), "
    "math::sum($known.map(|$p| record::id($p)))] }}"
)
KNOWN_NEAREST = (
    "{ LET $found = $start.{1..2+collect}->knows->person; "
    "LET $others = $found[WHERE $this != $start]; "
    "RETURN (SELECT id, vector::similarity::cosine(vector, $vector) AS score FROM $others "
    "ORDER BY score DESC LIMIT 10).map(|$p| record::id($p.id)) }"
)

# The questions of bench/pokec.py.
ROW = "[record::id(id), name, age, city]"
AGES = "SELECT age, count() AS people FROM person {}GROUP BY age"


def exact(steps: int, adults: bool) -> str:
    """A path may not use a relationship twice. For three and four steps all paths are walked,
    and those are dropped on which two hops are the same one."""
    only = "[WHERE age >= 18]" if adults else ""
    if steps < 3:
        found = f"$start{'->knows->person' * steps}{only}"
        if steps == 1:
            return f"SELECT VALUE [record::id(id)] FROM {found}"
    else:
        # A path here is the list of the people after the first one.
        same = ["($p[1] = $start AND $p[0] = $p[2])"]
        if steps == 4:
            same += [
                "($p[0] = $p[2] AND $p[1] = $p[3])",
                "($p[2] = $start AND $p[0] = $p[3])",
            ]
        # The parentheses end the recursion. What follows would else be part of every step.
        paths = f"($start.{{{steps}+path}}->knows->person)"
        ends = f"{paths}.filter(|$p| !({' OR '.join(same)})).map(|$p| $p[{steps - 1}])"
        found = f"array::distinct({ends}){only}"
    return f"RETURN array::distinct({found}).map(|$p| [record::id($p)])"


def up_to(steps: int, adults: bool, details: bool) -> str:
    only = "[WHERE age >= 18]" if adults else ""
    found = f"($start.{{1..{steps}+collect}}->knows->person){only}"
    return f"SELECT VALUE {ROW if details else '[record::id(id)]'} FROM {found}"


PATH = (
    "{{ LET $path = $source.{{..15+shortest=$target+inclusive}}->knows->{}; "
    "RETURN IF $path {{ [[$path.map(|$p| record::id($p))]] }} ELSE {{ [] }} }}"
)
POKEC = {
    "person": f"SELECT VALUE {ROW} FROM $person",
    "person_later": f"SELECT VALUE {ROW} FROM person WHERE id = $person",
    "any_friend": f"SELECT VALUE {ROW} FROM $start->knows->person LIMIT 1",
    "ages": AGES.format(""),
    "ages_adults": AGES.format("WHERE age >= 18 "),
    "ages_distinct": "SELECT count() AS ages FROM (SELECT age FROM person GROUP BY age) GROUP ALL",
    # An age of 0 is not truthy, so what is counted is that there is one.
    "count": "SELECT count() AS people, count(age != NONE) AS aged FROM person GROUP ALL",
    "age_range": "SELECT math::min(age) AS low, math::max(age) AS high, "
    "math::mean(age) AS mean FROM person GROUP ALL",
    "mutual": "SELECT VALUE [since, record::id(out), "
    "array::first(out->knows[WHERE out = $start].since)] "
    "FROM $start->knows WHERE out->knows[WHERE out = $start]",
    "pattern": "{ FOR $p IN $start.{3+path}->knows->person { "
    "IF !($p[1] = $start AND $p[0] = $p[2]) { "
    "LET $last = $p[2]<-knows<-person[WHERE $this != $p[1] "
    "AND !($this = $start AND $p[2] = $p[0])]; "
    f"IF $last {{ RETURN SELECT VALUE {ROW} FROM ONLY $last[0]; }}; }}; }}; RETURN []; }}",
    "path": PATH.format("person"),
    # The condition is part of every step of the search. The first person is checked before.
    "path_adults": "{ IF $source.age < 18 { RETURN []; }; "
    + PATH.format("(person WHERE age >= 18)")[2:],
    # There is no search for all shortest paths. With at most two steps, the middle of one is
    # whom the first person knows and who knows the second.
    "all_paths": "{ LET $first = $source->knows->person; "
    "RETURN IF $target IN $first { [[[record::id($source), record::id($target)]]] } "
    "ELSE { array::intersect($first, $target<-knows<-person)"
    ".map(|$m| [[record::id($source), record::id($m), record::id($target)]]) } }",
    # Numbers repeat among the guests, so they cannot be the record ids.
    "add_person": "CREATE guest SET number = $number RETURN VALUE [number]",
    "add_friend": "{ LET $edge = (RELATE ONLY $source->visits->$target); "
    "RETURN [[record::id($edge.in), record::table($edge.id), record::id($edge.out)]]; }",
    "add_friend_only": "RELATE $source->calls->$target RETURN NONE",
    "change": "UPDATE $person SET extra = -1 RETURN NONE",
}
for steps in (1, 2, 3, 4):
    POKEC[f"exact_{steps}"] = exact(steps, False)
    POKEC[f"exact_{steps}_adults"] = exact(steps, True)
for steps, adults, details in (
    *((2, adults, details) for details in (False, True) for adults in (False, True)),
    (3, True, True),
    (4, True, True),
):
    suffix = f"{'_adults' if adults else ''}{'_details' if details else ''}"
    POKEC[f"up_to_{steps}{suffix}"] = up_to(steps, adults, details)
# A record is in exactly one table, and a statement has to name the tables that it reads.
NO_BARE_NODE = Unsupported("Every node is in a table, which is its label, so none is without.")
ONE_LABEL = Unsupported("A node has exactly one label here, its table, and this needs seven.")
POKEC |= {
    "add_empty": NO_BARE_NODE,
    "add_pattern": NO_BARE_NODE,
    "add_big": ONE_LABEL,
    "add_100_big": ONE_LABEL,
    "change_any": Unsupported("A statement has to name the table that it changes."),
}
BETWEEN = (
    "SELECT count() AS n, math::sum(record::id(in)) AS source, "
    "math::sum(record::id(out)) AS target FROM {} GROUP ALL"
)
POKEC_PROOFS = {
    "add_person": "SELECT count() AS n, math::sum(number) AS total FROM guest GROUP ALL",
    "add_friend": BETWEEN.format("visits"),
    "add_friend_only": BETWEEN.format("calls"),
    "change": "SELECT count() AS n, math::sum(record::id(id)) AS total FROM person "
    "WHERE extra = -1 GROUP ALL",
}
COLUMNS = {
    "ages": ("age", "people"),
    "ages_adults": ("age", "people"),
    "ages_distinct": ("ages",),
    "count": ("people", "aged"),
    "age_range": ("low", "high", "mean"),
}


def person(id: int) -> RecordID:
    return RecordID("person", id)


def parameters(id: str, given: dict) -> dict:
    """The ids as record ids, under the names that the query uses."""
    if "source" in given:
        return {name: person(value) for name, value in given.items()}
    if "id" not in given:
        return {}
    if id == "add_person":
        return {"number": given["id"]}
    return {"person": person(given["id"]), "start": person(given["id"])}


class Connection(Client):
    def __init__(self, port: int):
        # The library gives up after 30 seconds by default, and the benchmark allows more.
        self.database = Surreal(f"ws://127.0.0.1:{port}", timeout=None)
        self.database.signin(LOGIN)
        self.database.use("main", "main")

    def ask(self, query: str, **variables):
        """The result of one statement."""
        return self.database.query(query, variables).first()

    def totals(self) -> list[int]:
        found = []
        for table, field in (("person", "age"), ("knows", "since")):
            query = f"SELECT count() AS n, math::sum({field}) AS total FROM {table} GROUP ALL"
            [row] = self.ask(query)
            found += [row["n"], row["total"]]
        return found

    def lookup(self, id: int) -> list:
        row = self.ask("SELECT name, age, city FROM ONLY $person", person=person(id))
        return [row["name"], row["age"], row["city"]]

    def within(self, id: int, steps: int) -> list[int]:
        return self.ask(WITHIN.format(steps), start=person(id))

    def by_city(self, low: int, high: int) -> list[list]:
        rows = self.ask(
            "SELECT city, count() AS people, math::sum(age) AS ages FROM person "
            "WHERE age >= $low AND age < $high GROUP BY city ORDER BY city",
            low=low,
            high=high,
        )
        return [[row["city"], row["people"], row["ages"]] for row in rows]

    def distance(self, source: int, target: int) -> int | None:
        return self.ask(
            "{ LET $path = $source.{..+shortest=$target}->knows->person; "
            "RETURN IF $path { array::len($path) } }",
            source=person(source),
            target=person(target),
        )

    def write(self, query: str, **variables):
        try:
            return self.ask(query, **variables)
        except ServerError as error:
            if "conflict" in str(error).lower():
                raise Retry(str(error)) from None
            raise

    def write_one(self, row: dict) -> None:
        # The braces make this one statement, and so one transaction.
        self.write(
            "{ CREATE $person SET name = $name, age = $age, city = $city RETURN NONE; "
            "RELATE $person->knows->$friend SET since = $since RETURN NONE; }",
            person=person(row["id"]),
            friend=person(row["friend"]),
            name=row["name"],
            age=row["age"],
            city=row["city"],
            since=row["since"],
        )

    def write_many(self, rows: list[dict]) -> None:
        self.write(
            "{ INSERT INTO person $people RETURN NONE; "
            "INSERT RELATION INTO knows $knows RETURN NONE; }",
            people=[{key: row[key] for key in ("id", "name", "age", "city")} for row in rows],
            knows=[
                {"in": person(row["id"]), "out": person(row["friend"]), "since": row["since"]}
                for row in rows
            ],
        )

    def nearest(self, vector, width):
        found = self.ask(NEAR.format(width), vector=vector)
        return [record.id for record in found]

    def nearest_known(self, vector, width):
        return self.ask(NEAREST_KNOWN.format(width), vector=vector)

    def known_nearest(self, id, vector):
        return self.ask(KNOWN_NEAREST, start=person(id), vector=vector)

    def pokec(self, id, given):
        query = POKEC[id]
        if isinstance(query, Unsupported):
            raise query
        writes = id.startswith("add_") or id == "change"
        found = (self.write if writes else self.ask)(query, **parameters(id, given))
        if id in COLUMNS:
            return [[row[name] for name in COLUMNS[id]] for row in found]
        # A statement in braces gives one value, here a list of rows or one row.
        if id == "pattern" and found and not isinstance(found[0], list):
            return [found]
        return found or []

    def pokec_proof(self, id):
        if isinstance(query := POKEC[id], Unsupported):
            raise query
        found = self.ask(POKEC_PROOFS[id])
        width = 3 if id.startswith("add_friend") else 2
        return list(found[0].values()) if found else [0] * width

    def close(self) -> None:
        self.database.close()


class SurrealDB(System):
    name = "SurrealDB"
    version = "4.0.2"
    kind = "server"
    client = "WebSocket, surrealdb 3.0.0 for Python"
    loader = "surreal import of INSERT and INSERT RELATION statements, 1,000 records each"
    defaults = "Every commit reaches the disk before it is confirmed."
    sync = "default"
    synced = "The default sync mode of the SurrealKV engine is every commit."
    # A search has to give its ef, so there is no default for that one.
    width = 40
    vectors = (
        "HNSW with M 12, M0 24, EFC 150 and F32 vectors, the defaults, and ef 40, the value in "
        "the documentation's example, as a search has to give one"
    )
    note = (
        "Queries are in SurrealQL. The id of a person is its record id, which needs no index of "
        "its own. Shortest paths look at most 256 steps far."
    )

    def convert(self, people, knows, folder):
        """The same rows as SurrealQL, in the form that surreal export writes."""
        folder.chmod(0o755)
        self.files = folder
        target = folder / "graph.surql"
        with target.open("w") as new:
            new.write("OPTION IMPORT;\n")
            for source, statement, record in (
                (people, "INSERT INTO person", PERSON),
                (knows, "INSERT RELATION INTO knows", KNOWS),
            ):
                with source.open() as old:
                    old.readline()
                    records = (record.format(*line.rstrip("\r\n").split(",")) for line in old)
                    while part := list(islice(records, BATCH)):
                        new.write(f"{statement} [{','.join(part)}] RETURN NONE;\n")
        target.chmod(0o644)
        return target, target

    @contextmanager
    def running(self, folder, synced):
        options = ["-e", "SURREAL_ONLINE_VERSION_CHECK=false", "-v", f"{self.files}:/files:ro"]
        # The image's own user cannot write to a new volume.
        options += ["--user", "root", "-v", "/data"]
        command = ("start", "--user", "root", "--pass", "secret", "surrealkv:///data/db")
        with container(IMAGE, *options, ports=(8000,), command=command) as self.box:
            self.port = port_of(self.box, 8000)
            wait_until(lambda: Connection(self.port).close() is None, 90)
            yield

    def load(self, people, knows):
        docker(
            "exec", self.box, "/surreal", "import", "--endpoint", "http://127.0.0.1:8000",
            "--user", "root", "--pass", "secret", "--namespace", "main", "--database", "main",
            f"/files/{people.name}",
        )  # fmt: skip

    def add_vectors(self, vectors):
        client = self.connect()
        for rows in rows_of(vectors, 1000):
            client.ask(
                "FOR $row IN $rows { UPDATE $row.person SET vector = $row.vector RETURN NONE; }",
                rows=[{"person": person(r["id"]), "vector": r["vector"]} for r in rows],
            )
        # Without CONCURRENTLY the statement builds the index before it returns.
        client.ask(
            "DEFINE INDEX person_vector ON person FIELDS vector HNSW DIMENSION 128 DIST COSINE"
        )
        client.close()

    def prepare_writes(self):
        client = self.connect()
        client.ask("DEFINE TABLE guest")
        for table in ("visits", "calls"):
            client.ask(f"DEFINE TABLE {table} TYPE RELATION IN person OUT person")
        client.close()

    def connect(self):
        return Connection(self.port)

    def disk(self):
        """The image has no du, so the files are copied out and measured."""
        with tempfile.TemporaryDirectory() as folder:
            docker("cp", f"{self.box}:/data/.", folder)
            return folder_size(Path(folder))


SYSTEM = SurrealDB
