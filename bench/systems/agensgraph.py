# /// script
# requires-python = ">=3.12"
# dependencies = ["psycopg[binary]==3.3.11"]
# ///
"""AgensGraph, a fork of PostgreSQL."""

import json
import re
from contextlib import contextmanager

import psycopg
from psycopg.types.json import Jsonb

from bench.system import (
    CYPHER,
    CypherClient,
    System,
    Unsupported,
    container,
    port_of,
    size_inside,
)
from probes.common import wait_until

IMAGE = (
    "skaiworldwide/agensgraph:v2.18.6.1-bookworm"
    "@sha256:2a227580d0d4c1a764ba3efb45b996fd10edf3d1bcfb2399e417fc8a343c98f0"
)
PASSWORD = "secret"
DATA = "/var/lib/postgresql/18/docker"
# The number that the first vertex label of a new graph gets. Vertex ids are "label.number".
PEOPLE = 3


def connect(port: int) -> psycopg.Connection:
    return psycopg.connect(
        host="127.0.0.1", port=port, user="agens", password=PASSWORD, dbname="postgres",
        autocommit=True,
    )  # fmt: skip


ONE_LABEL = Unsupported("A node has at most one label here, and this needs seven.")


class Connection(CypherClient):
    # The same question. AgensGraph takes no parameter in WITH, so the values of the new person are
    # parameters of their own.
    TEXT = CYPHER | {
        "write_single": "MATCH (friend:Person {id: $friend}) "
        "CREATE (:Person {id: $id, name: $name, age: $age, city: $city})"
        "-[:KNOWS {since: $since}]->(friend)",
    }

    POKEC = {
        # The search that takes a condition for each step is dijkstra, here with 1 for every step.
        "path_adults": "MATCH (a:Person {id: $source}), (b:Person {id: $target}), "
        "p = dijkstra((a)-[k:KNOWS]->(b), 1, (endnode(k)).age >= 18) "
        "WHERE a.age >= 18 AND length(p) <= 15 RETURN [n IN nodes(p) | n.id]",
        "add_big": ONE_LABEL,
        "add_100_big": ONE_LABEL,
    }

    def __init__(self, port: int):
        self.connection = connect(port)
        self.connection.execute("SET graph_path = people")

    def rows(self, query: str, **parameters) -> list[list]:
        """A prepared statement. Properties are JSON, and so are the values compared with them."""
        query = re.sub(r"\$(\w+)", r"%(\1)s", query)
        bound = {name: Jsonb(value) for name, value in parameters.items()}
        done = self.connection.execute(query, bound or None, prepare=True)
        return [list(row) for row in done.fetchall()] if done.description else []

    def write_one(self, row: dict) -> None:
        self.rows(self.TEXT["write_single"], **row)

    def close(self) -> None:
        self.connection.close()


class AgensGraph(System):
    name = "AgensGraph"
    version = "2.18.6.1"
    kind = "server"
    client = "PostgreSQL protocol, psycopg 3.3.11 for Python"
    loader = "COPY into the label tables, then CREATE PROPERTY INDEX"
    defaults = "Every commit reaches the disk before it is confirmed."
    sync = "default"
    synced = "PostgreSQL's synchronous_commit and fsync are on by default."

    def convert(self, people, knows, folder):
        """One line per person with the properties as JSON, and per relationship with the ids
        that AgensGraph will give to both ends."""
        vertices, edges = folder / "people.copy", folder / "knows.copy"
        with people.open() as old, vertices.open("w") as new:
            old.readline()
            for number, line in enumerate(old, 1):
                id, name, age, city = line.rstrip("\r\n").split(",")
                assert int(id) == number, "the ids must count from 1"
                row = {"id": number, "name": name, "age": int(age), "city": city}
                new.write(json.dumps(row) + "\n")
        with knows.open() as old, edges.open("w") as new:
            old.readline()
            for line in old:
                source, target, since = line.rstrip("\r\n").split(",")
                new.write(f'{PEOPLE}.{source}\t{PEOPLE}.{target}\t{{"since": {since}}}\n')
        return vertices, edges

    @contextmanager
    def running(self, folder, synced):
        options = ["-e", f"POSTGRES_PASSWORD={PASSWORD}"]
        with container(IMAGE, *options, ports=(5432,), command=("postgres",)) as self.box:
            self.port = port_of(self.box, 5432)
            wait_until(lambda: connect(self.port).close() is None, 90)
            yield

    def load(self, people, knows):
        """As in the guide "Loading data": indexes off, COPY, rebuild, ANALYZE, graph metadata."""
        with connect(self.port) as database, database.cursor() as cursor:
            for statement in (
                "CREATE GRAPH people",
                "SET graph_path = people",
                "CREATE VLABEL Person",
                "CREATE ELABEL KNOWS",
                "ALTER VLABEL Person DISABLE INDEX",
                "ALTER ELABEL KNOWS DISABLE INDEX",
                "SET enable_graph_dml = on",
            ):
                cursor.execute(statement)
            cursor.execute("SELECT graph_labid('people.person')")
            assert cursor.fetchone() == (PEOPLE,)
            for target, path in (
                ("people.person (properties)", people),
                ('people.knows (start, "end", properties)', knows),
            ):
                with cursor.copy(f"COPY {target} FROM STDIN") as copy, path.open("rb") as file:
                    while block := file.read(2**20):
                        copy.write(block)
            for statement in (
                "SET enable_graph_dml = off",
                "REINDEX VLABEL Person",
                "REINDEX ELABEL KNOWS",
                "CREATE PROPERTY INDEX ON Person (id)",
                "ANALYZE people.person",
                "ANALYZE people.knows",
                "SELECT regather_graphmeta()",
            ):
                cursor.execute(statement)

    def connect(self):
        return Connection(self.port)

    def disk(self):
        with connect(self.port) as database:
            database.execute("CHECKPOINT")
        return size_inside(self.box, DATA)


SYSTEM = AgensGraph
