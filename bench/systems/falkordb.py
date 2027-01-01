# /// script
# requires-python = ">=3.12"
# dependencies = ["falkordb==1.8.2", "falkordb-bulk-loader==1.2.0"]
# ///
"""FalkorDB. The survey's maintainer works on it."""

import sys
from contextlib import contextmanager
from pathlib import Path

from falkordb import FalkorDB as Connection

from bench.pokec import LONG, each_once, named
from bench.system import (
    COUNT_KNOWS,
    COUNT_PEOPLE,
    CYPHER,
    WHOLE,
    CypherClient,
    System,
    Unsupported,
    container,
    docker,
    in_parts,
    port_of,
    rows_of,
    run,
    size_inside,
    with_header,
)
from probes.common import wait_until

COUNT_KNOWS_OF = (
    "MATCH (a:Person) WHERE a.id >= $low AND a.id < $high "
    "MATCH (a)-[k:KNOWS]->(:Person) RETURN count(k), sum(k.since)"
)

# The search looks at as many candidates as it is asked for, if that is more than efRuntime.
NEAREST = (
    "CALL db.idx.vector.queryNodes('Person', 'vector', $width, vecf32($vector)) "
    "YIELD node AS p, score WITH p, score ORDER BY score LIMIT 10 "
)
NEAREST_KNOWN = NEAREST + (
    "OPTIONAL MATCH (p)-[:KNOWS]->(f:Person) "
    "RETURN collect(DISTINCT p.id), count(DISTINCT f.id), sum(DISTINCT f.id)"
)
KNOWN_NEAREST = (
    "MATCH (a:Person {id: $id})-[:KNOWS*1..2]->(b:Person) WHERE b.id <> $id WITH DISTINCT b "
    "RETURN b.id ORDER BY vec.cosineDistance(b.vector, vecf32($vector)) LIMIT 10"
)


class Graph(CypherClient):
    # The same question. FalkorDB takes shortestPath only in WITH and RETURN.
    TEXT = CYPHER | {
        "shortest_path": "MATCH (a:Person {id: $source}), (b:Person {id: $target}) "
        "RETURN length(shortestPath((a)-[:KNOWS*]->(b)))"
    }

    POKEC = {
        "path": "MATCH (a:Person {id: $source}), (b:Person {id: $target}) "
        "WITH shortestPath((a)-[:KNOWS*..15]->(b)) AS p RETURN [n IN nodes(p) | n.id]",
        "path_adults": Unsupported(
            "Its shortest path search has no condition on the people along the way."
        ),
        # Without names it does not tell apart the paths between two people, and may follow a
        # relationship twice.
        **{id: named(id) for id in LONG},
        # With only the names, LIMIT 1 often finds nothing where there are many answers.
        "pattern": each_once("pattern"),
    }

    def __init__(self, port: int):
        self.connection = Connection(port=port)
        self.graph = self.connection.select_graph("people")

    def rows(self, query: str, **parameters) -> list[list]:
        return self.graph.query(query, parameters).result_set

    def totals(self) -> list[int]:
        [people] = self.rows(COUNT_PEOPLE)
        if people[0] < WHOLE:
            [knows] = self.rows(COUNT_KNOWS)
        else:  # a query may take one second, and this one takes longer on the large graph
            knows = in_parts(
                people[0], lambda low, high: self.rows(COUNT_KNOWS_OF, low=low, high=high)[0]
            )
        return [*people, *knows]

    def nearest(self, vector, width):
        found = self.rows(NEAREST + "RETURN p.id", vector=vector, width=width)
        return [id for (id,) in found]

    def nearest_known(self, vector, width):
        return self.rows(NEAREST_KNOWN, vector=vector, width=width)[0]

    def known_nearest(self, id, vector):
        return [id for (id,) in self.rows(KNOWN_NEAREST, id=id, vector=vector)]

    def close(self) -> None:
        self.connection.connection.close()


class FalkorDB(System):
    name = "FalkorDB"
    version = "6.4.1"
    kind = "server"
    client = "Redis protocol, falkordb 1.8.2 for Python"
    faster_client = "hiredis==3.5.0"
    loader = "falkordb-bulk-loader 1.2.0, with its index option"
    defaults = "Commits are kept in memory and saved by periodic snapshots."
    sync = "option"
    synced = "appendonly yes, appendfsync always"
    note = (
        "For the questions about Pokec, two limits of its image are lifted: 10,000 rows in one "
        "answer and one second for a query. Questions about long paths name every "
        "relationship, because otherwise a path may use one twice."
    )
    width = 10
    vectors = "HNSW with M 16, efConstruction 200 and efRuntime 10, the defaults"

    def convert(self, people, knows, folder):
        return (
            with_header(people, folder / "Person.csv", "id:ID,name:STRING,age:INT,city:STRING"),
            with_header(knows, folder / "KNOWS.csv", ":START_ID,:END_ID,since:INT"),
        )

    @contextmanager
    def running(self, folder, synced):
        options = ["-e", "BROWSER=0"]
        if synced:
            options += ["-e", "REDIS_ARGS=--appendonly yes --appendfsync always"]
        with container(f"falkordb/falkordb:{self.version}", *options, ports=(6379,)) as self.box:
            self.port = port_of(self.box, 6379)
            wait_until(lambda: Connection(port=self.port).connection.ping(), 60)
            settings = Connection(port=self.port).connection.config_get("append*")
            assert settings["appendonly"] == ("yes" if synced else "no"), settings
            assert not synced or settings["appendfsync"] == "always", settings
            yield

    def load(self, people, knows):
        loader = Path(sys.executable).with_name("falkordb-bulk-insert")
        # Its client gives up when the server is busy for five seconds. Only our limit should count.
        server = f"redis://127.0.0.1:{self.port}?socket_timeout=1300"
        run(
            loader, "people", "--server-url", server, "--enforce-schema",
            "--id-type", "INTEGER", "--nodes", people, "--relations", knows, "--index", "Person:id",
        )  # fmt: skip

    def allow(self, clients):
        """The image lets 25 queries wait and refuses more."""
        connection = Connection(port=self.port)
        connection.config_set("MAX_QUEUED_QUERIES", 1000)
        connection.connection.close()

    def allow_long_answers(self):
        """Its image ends an answer after 10,000 rows, without an error, and a query after one
        second."""
        connection = Connection(port=self.port)
        connection.config_set("RESULTSET_SIZE", -1)
        connection.config_set("TIMEOUT", 0)
        connection.connection.close()

    def add_vectors(self, vectors):
        graph = self.connect()
        for rows in rows_of(vectors, 1000):
            graph.rows(
                "UNWIND $rows AS row MATCH (p:Person {id: row.id}) "
                "SET p.vector = vecf32(row.vector)",
                rows=rows,
            )
        graph.rows(
            "CREATE VECTOR INDEX FOR (p:Person) ON (p.vector) "
            "OPTIONS {dimension: 128, similarityFunction: 'cosine'}"
        )
        wait_until(
            lambda: all(
                row[-1] == "OPERATIONAL"
                for row in graph.rows("CALL db.indexes() YIELD label, status RETURN label, status")
            ),
            600,
        )
        graph.close()

    def connect(self):
        return Graph(self.port)

    def disk(self):
        """After a snapshot, because the graph is otherwise only in memory."""
        docker("exec", self.box, "redis-cli", "SAVE")
        return size_inside(self.box, "/var/lib/falkordb/data")


SYSTEM = FalkorDB
