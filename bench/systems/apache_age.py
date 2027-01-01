# /// script
# requires-python = ">=3.12"
# dependencies = ["psycopg[binary]==3.3.11"]
# ///
"""Apache AGE, an extension of PostgreSQL."""

import json
import re
from contextlib import contextmanager

import psycopg

from bench.pokec import CYPHER as POKEC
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
    "apache/age:release_PG18_1.8.0"
    "@sha256:47a0b054c3663a3e64a25fc0c5a982f1b58348019274b326a691cdf77f78eb58"
)
PASSWORD = "secret"
DATA = "/var/lib/postgresql/18/docker"


def connect(port: int) -> psycopg.Connection:
    connection = psycopg.connect(
        host="127.0.0.1", port=port, user="postgres", password=PASSWORD, dbname="postgres",
        autocommit=True,
    )  # fmt: skip
    connection.execute('SET search_path = ag_catalog, "$user", public')
    return connection


TRAVERSAL = (
    "MATCH (a:Person)-[:KNOWS*1..{}]->(b:Person) WHERE a.id = $id AND b.id <> $id "
    "WITH DISTINCT b RETURN count(b), sum(b.id)"
)
CREATE = (
    "MATCH (friend:Person) WHERE friend.id = row.friend "
    "CREATE (:Person {id: row.id, name: row.name, age: row.age, city: row.city})"
    "-[:KNOWS {since: row.since}]->(friend)"
)
# AGE has no statement that indexes a property. This is the PostgreSQL index on the expression that
# the WHERE condition compares.
INDEX = (
    'CREATE INDEX ON people."Person" (ag_catalog.agtype_access_operator('
    """VARIADIC ARRAY[properties, '"id"'::agtype]))"""
)


ONE_LABEL = Unsupported("A node has at most one label here, and this needs seven.")


def indexed(query: str) -> str:
    """The same question with the ids in a WHERE condition."""
    conditions = []

    def condition(found: re.Match) -> str:
        name = found[1] or "a"
        conditions.append(f"{name}.id = {found[3]}")
        return f"({name}{found[2]})"

    query = re.sub(r"\((\w*)((?::Person)?) \{id: (\$\w+)\}\)", condition, query)
    if not conditions:
        return query
    start, clause, rest = re.split(r" (WHERE|RETURN|SET|CREATE) ", query, maxsplit=1)
    clause = "AND" if clause == "WHERE" else clause
    return f"{start} WHERE {' AND '.join(conditions)} {clause} {rest}"


def paths(function: str, most: int) -> str:
    """The SQL functions for shortest paths, which Cypher can call without the prefix "age_"."""
    return (
        "MATCH (a:Person), (b:Person) WHERE a.id = $source AND b.id = $target "
        f"WITH {function}(a, b, 'KNOWS', 'out', 1, {most}) AS p RETURN [n IN nodes(p) | n.id]"
    )


class Connection(CypherClient):
    # The same questions. AGE uses an index on a property only for a WHERE condition, not for
    # {id: $id} in a pattern.
    TEXT = CYPHER | {
        "lookup": "MATCH (p:Person) WHERE p.id = $id RETURN p.name, p.age, p.city",
        "steps_1": "MATCH (a:Person)-[:KNOWS]->(b:Person) WHERE a.id = $id AND b.id <> $id "
        "WITH DISTINCT b RETURN count(b), sum(b.id)",
        "steps_2": TRAVERSAL.format(2),
        "steps_3": TRAVERSAL.format(3),
        "write_single": "WITH $row AS row " + CREATE,
        "write_batch": "UNWIND $rows AS row " + CREATE,
    }

    POKEC = {id: indexed(query) for id, query in POKEC.items()} | {
        "path": paths("shortest_path", 15),
        "path_adults": Unsupported(
            "Its shortest path search has no condition on the people along the way."
        ),
        "all_paths": paths("all_shortest_paths", 2),
        "add_big": ONE_LABEL,
        "add_100_big": ONE_LABEL,
    }

    def __init__(self, port: int):
        self.connection = connect(port)

    def select(self, statement: str, parameters: dict) -> list[list]:
        """Cypher parameters are one agtype map, bound to a prepared statement."""
        bound = [json.dumps(parameters)] if parameters else []
        found = self.connection.execute(statement, bound, prepare=True)
        return [[None if v is None else json.loads(v) for v in row] for row in found]

    def rows(self, query: str, **parameters) -> list[list]:
        # SQL has to name the returned columns. A write returns none, but one must be named.
        returned = query.partition("RETURN ")[2].partition(" ORDER BY")[0]
        columns = ", ".join(f"c{i} agtype" for i in range(returned.count(",") + 1))
        argument = ", %s" if parameters else ""
        statement = f"SELECT * FROM cypher('people', $q$ {query} $q${argument}) AS ({columns})"
        return self.select(statement, parameters)

    def distance(self, source: int, target: int) -> int | None:
        # AGE's Cypher has no shortestPath. It has this SQL function, which takes internal ids.
        ends = (
            "MATCH (a:Person), (b:Person) WHERE a.id = $source AND b.id = $target "
            "RETURN id(a), id(b)"
        )
        found = self.select(
            f"SELECT age_length(path) FROM cypher('people', $q$ {ends} $q$, %s)"
            " AS (a agtype, b agtype),"
            """ LATERAL age_shortest_path('"people"'::agtype, a, b,"""
            """ '"KNOWS"'::agtype, '"out"'::agtype) AS path""",
            {"source": source, "target": target},
        )
        return found[0][0] if found else None

    def close(self) -> None:
        self.connection.close()


class ApacheAGE(System):
    name = "Apache AGE"
    version = "1.8.0"
    kind = "server"
    client = "PostgreSQL protocol, psycopg 3.3.11 for Python"
    loader = "AGE's load_labels_from_file and load_edges_from_file, then CREATE INDEX on the id"
    defaults = "Every commit reaches the disk before it is confirmed."
    sync = "default"
    synced = "PostgreSQL's synchronous_commit and fsync are on by default."
    note = "Cypher runs inside SQL. Shortest paths use the SQL function age_shortest_path."

    def convert(self, people, knows, folder):
        """The loader wants the labels of both ends in the edge file."""
        folder.chmod(0o755)
        self.files = folder
        vertices = folder / "people.csv"
        vertices.write_bytes(people.read_bytes())
        edges = folder / "knows.csv"
        with knows.open() as old, edges.open("w") as new:
            old.readline()
            new.write("start_id,start_vertex_type,end_id,end_vertex_type,since\n")
            for line in old:
                source, target, since = line.rstrip("\r\n").split(",")
                new.write(f"{source},Person,{target},Person,{since}\n")
        vertices.chmod(0o644)
        edges.chmod(0o644)
        return vertices, edges

    @contextmanager
    def running(self, folder, synced):
        # The loader only reads files from /tmp/age.
        options = ["-e", f"POSTGRES_PASSWORD={PASSWORD}", "-v", f"{self.files}:/tmp/age:ro"]
        server = ("postgres", "-c", "shared_preload_libraries=age")
        with container(IMAGE, *options, ports=(5432,), command=server) as self.box:
            self.port = port_of(self.box, 5432)
            wait_until(lambda: connect(self.port).close() is None, 90)
            yield

    def load(self, people, knows):
        with connect(self.port) as database:
            for statement in (
                "CREATE EXTENSION IF NOT EXISTS age",
                "SELECT create_graph('people')",
                "SELECT create_vlabel('people', 'Person')",
                "SELECT create_elabel('people', 'KNOWS')",
                # The last argument keeps numbers as numbers.
                f"SELECT load_labels_from_file('people', 'Person', '{people.name}', true, true)",
                f"SELECT load_edges_from_file('people', 'KNOWS', '{knows.name}', true)",
                INDEX,  # AGE itself indexes both ends of every relationship
                "ANALYZE",
            ):
                database.execute(statement)

    def connect(self):
        return Connection(self.port)

    def disk(self):
        with connect(self.port) as database:
            database.execute("CHECKPOINT")
        return size_inside(self.box, DATA)


SYSTEM = ApacheAGE
