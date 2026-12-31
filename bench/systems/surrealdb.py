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


def person(id: int) -> RecordID:
    return RecordID("person", id)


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

    def write(self, query: str, **variables) -> None:
        try:
            self.ask(query, **variables)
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

    def connect(self):
        return Connection(self.port)

    def disk(self):
        """The image has no du, so the files are copied out and measured."""
        with tempfile.TemporaryDirectory() as folder:
            docker("cp", f"{self.box}:/data/.", folder)
            return folder_size(Path(folder))


SYSTEM = SurrealDB
