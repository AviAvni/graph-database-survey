# /// script
# requires-python = ">=3.12"
# dependencies = ["redis==8.2.1"]
# ///
"""Samyama."""

import json
from contextlib import contextmanager
from itertools import islice

from redis import Redis

from bench.pokec import CYPHER as POKEC
from bench.system import (
    CYPHER,
    CypherClient,
    System,
    Unsupported,
    container,
    port_of,
    rows_of,
    size_beside,
)
from probes.common import wait_until

IMAGE = (
    "ghcr.io/samyama-ai/samyama-graph:1.21.0"
    "@sha256:1b10b4ed88c6eaef5161157f236d3ce41cea7598bff81f2a389be1bad170eb25"
)

# ef is the width of one search. It has to be written into the query, a parameter is refused.
NEAREST = (
    "CALL db.index.vector.queryNodes('person_vector', 10, $vector, {{ef: {width}}}) YIELD node "
)
# An OPTIONAL MATCH after the search reads every person, so the ten are unwound and matched, and
# their ids are collected before that, to keep those who know nobody. The list of whom they know is
# made distinct before the sum, because Samyama's sum(DISTINCT) adds up repeated values too.
NEAREST_KNOWN = NEAREST + (
    "WITH collect(node.id) AS found, collect(node) AS near "
    "UNWIND near AS p MATCH (p)-[:KNOWS]->(f:Person) "
    "WITH found, collect(DISTINCT f.id) AS known "
    "UNWIND known AS k RETURN found, count(k), sum(k)"
)
KNOWN_NEAREST = (
    "MATCH (a:Person {id: $id})-[:KNOWS*1..2]->(b:Person) WHERE b.id <> $id WITH DISTINCT b "
    "RETURN b.id ORDER BY vector.similarity.cosine(b.vector, $vector) DESC LIMIT 10"
)


def each_length(id: str) -> str:
    """A question about everybody within some steps, as a union of the exact lengths. A pattern
    such as *1..2 never gives the person that it starts from, even if a path leads back."""
    query = POKEC[id]
    most = int(id[len("up_to_")])
    lengths = ["-[:KNOWS]->()" * (steps - 1) + "-[:KNOWS]->" for steps in range(1, most + 1)]
    return " UNION ".join(query.replace(f"-[:KNOWS*1..{most}]->", length) for length in lengths)


def batches(rows, size: int = 100_000):
    rows = iter(rows)
    while batch := list(islice(rows, size)):
        yield batch


def graph_query(connection: Redis, query: str, **parameters) -> list[list]:
    pairs = [part for key, value in parameters.items() for part in (key, json.dumps(value))]
    reply = connection.execute_command("GRAPH.QUERY", "default", query, *pairs)
    return reply[1:]  # the first row names the columns


class Graph(CypherClient):
    # The same write. Written as in the reference, with `WITH $row AS row` in front, the friend is
    # found by a scan of all people; with the value given directly, the index is used.
    TEXT = CYPHER | {
        "write_single": "MATCH (friend:Person {id: $friend}) "
        "CREATE (:Person {id: $id, name: $name, age: $age, city: $city})"
        "-[:KNOWS {since: $since}]->(friend)"
    }

    POKEC = {id: each_length(id) for id in POKEC if id.startswith("up_to_")} | {
        # The limit in a pattern such as *..15 is not looked at here, so it is a condition too.
        "path": POKEC["path"].replace("RETURN", "WHERE length(p) <= 15 RETURN"),
        "all_paths": POKEC["all_paths"].replace("RETURN", "WHERE length(p) <= 2 RETURN"),
        "path_adults": Unsupported(
            "Its shortest path search finds a path first and only then looks at the people on it."
        ),
    }

    def __init__(self, port: int):
        # The client gives up after five seconds by default. Only our limit should count.
        self.connection = Redis(
            port=port, decode_responses=True, single_connection_client=True, socket_timeout=None
        )

    def rows(self, query: str, **parameters) -> list[list]:
        return graph_query(self.connection, query, **parameters)

    def pokec(self, id, given):
        rows = super().pokec(id, given)
        if id == "age_range":  # the reply has a number with a fraction as a text
            [[*ends, average]] = rows
            return [[*ends, float(average)]]
        return rows

    def write_one(self, row: dict) -> None:
        self.rows(self.TEXT["write_single"], **row)

    def nearest(self, vector, width):
        found = self.rows(NEAREST.format(width=width) + "RETURN node.id", vector=vector)
        return [id for (id,) in found]

    def nearest_known(self, vector, width):
        return self.rows(NEAREST_KNOWN.format(width=width), vector=vector)[0]

    def known_nearest(self, id, vector):
        return [id for (id,) in self.rows(KNOWN_NEAREST, id=id, vector=vector)]

    def close(self) -> None:
        self.connection.close()


class Samyama(System):
    name = "Samyama"
    version = "1.21.0"
    kind = "server"
    faster_client = "hiredis==3.5.0"
    client = "Redis protocol, redis 8.2.1 for Python"
    loader = "LOAD CSV, after CREATE INDEX, with at most 100,000 relationships in one file"
    defaults = "A commit is written but not synced to disk, so a power loss can undo it."
    sync = "option"
    synced = "SAMYAMA_FSYNC=1"
    width = 64
    vectors = "HNSW with m 16, efConstruction 200 and ef 64 for ten results, the defaults"

    def convert(self, people, knows, folder):
        folder.chmod(0o755)
        self.files = folder
        (folder / people.name).write_bytes(people.read_bytes())
        (folder / people.name).chmod(0o644)
        # One transaction with a million relationships needs more than 4 GB of memory.
        with knows.open() as source:
            header = source.readline()
            for number, rows in enumerate(batches(source)):
                part = folder / f"knows-{number}.csv"
                part.write_text(header + "".join(rows))
                part.chmod(0o644)
        return folder / people.name, folder

    @contextmanager
    def running(self, folder, synced):
        options = ["-v", "/data", "-v", f"{self.files}:/import:ro"]
        if synced:
            options += ["-e", "SAMYAMA_FSYNC=1"]
        command = ("/usr/local/bin/samyama", "--host", "0.0.0.0", "--data-path", "/data")
        command += ("--import-dir", "/import")
        with container(IMAGE, *options, ports=(6379,), command=command) as self.box:
            self.port = port_of(self.box, 6379)
            wait_until(lambda: Redis(port=self.port).ping(), 60)
            yield

    def load(self, people, knows):
        connection = Redis(port=self.port, decode_responses=True, socket_timeout=None)
        graph_query(connection, "CREATE INDEX ON :Person(id)")
        graph_query(
            connection,
            f"LOAD CSV WITH HEADERS FROM '{people.name}' AS row CREATE (:Person "
            "{id: toInteger(row.id), name: row.name, age: toInteger(row.age), city: row.city})",
        )
        # The values are converted in a WITH, so that both MATCH clauses use the index. With
        # toInteger() inside the patterns, every pair of people is compared.
        for part in sorted(knows.glob("knows-*.csv")):
            graph_query(
                connection,
                f"LOAD CSV WITH HEADERS FROM '{part.name}' AS row "
                "WITH toInteger(row.source) AS s, toInteger(row.target) AS t, "
                "toInteger(row.since) AS since "
                "MATCH (a:Person {id: s}) MATCH (b:Person {id: t}) "
                "CREATE (a)-[:KNOWS {since: since}]->(b)",
            )
        connection.close()

    def add_vectors(self, vectors):
        # The client gives up after 5 seconds by default, and building the index can take longer.
        connection = Redis(port=self.port, decode_responses=True, socket_timeout=None)
        for rows in rows_of(vectors, 1000):
            graph_query(
                connection,
                "UNWIND $rows AS row MATCH (p:Person {id: row.id}) SET p.vector = row.vector",
                rows=rows,
            )
        # This builds the index from the vectors that are there before it answers.
        graph_query(
            connection,
            "CREATE VECTOR INDEX person_vector FOR (p:Person) ON (p.vector) "
            "OPTIONS {dimensions: 128, similarity: 'cosine'}",
        )
        connection.close()

    def connect(self):
        return Graph(self.port)

    def disk(self):
        return size_beside(self.box, "/data")


SYSTEM = Samyama
