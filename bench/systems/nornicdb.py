# /// script
# requires-python = ">=3.12"
# dependencies = ["neo4j==6.4.1"]
# ///
"""NornicDB, run as a server."""

import csv
import platform
import re
from contextlib import contextmanager
from itertools import batched

from neo4j import GraphDatabase
from neo4j.exceptions import Neo4jError

from bench.system import (
    CypherClient,
    Retry,
    System,
    container,
    docker,
    port_of,
    rows_of,
    size_inside,
)
from probes.common import wait_until

# The headless images leave out the web interface and the models.
IMAGES = {
    "arm64": (
        "arm64-metal",
        "a6378eb2eaeded19b0d010e55c59501436e131fe16761c16ff9f54f9b8766cb7",
    ),
    "amd64": (
        "amd64-cpu",
        "449bb0314e97706d472cf35b6e74b3722655c9609755ab62daa6c353675c603d",
    ),
}
BATCH = 1000
INDEX = "CREATE INDEX person_id FOR (p:Person) ON (p.id)"
# The documented bulk import: batches of rows as a parameter.
ADD_PEOPLE = "UNWIND $rows AS row CREATE (p:Person) SET p = row"
ADD_KNOWS = """UNWIND $rows AS row
MATCH (a:Person {id: row.source})
MATCH (b:Person {id: row.target})
CREATE (a)-[:KNOWS {since: row.since}]->(b)"""

# The procedure has no setting for one search, so it is asked for `width` people.
NEAREST = (
    "CALL db.index.vector.queryNodes('person_vector', $width, $vector) YIELD node, score "
    "WITH node, score ORDER BY score DESC LIMIT 10 "
)
NEAREST_KNOWN = NEAREST + (
    "OPTIONAL MATCH (node)-[:KNOWS]->(f:Person) "
    "RETURN collect(DISTINCT node.id), count(DISTINCT f.id), sum(DISTINCT f.id)"
)
KNOWN_NEAREST = (
    "MATCH (a:Person {id: $id})-[:KNOWS*1..2]->(b:Person) WHERE b.id <> $id WITH DISTINCT b "
    "RETURN b.id ORDER BY vector.similarity.cosine(b.vector, $vector) DESC LIMIT 10"
)


class Session(CypherClient):
    def __init__(self, driver):
        self.session = driver.session()

    def rows(self, query: str, **parameters) -> list[list]:
        return [record.values() for record in self.session.run(query, parameters)]

    def nearest(self, vector, width):
        found = self.rows(NEAREST + "RETURN node.id", vector=vector, width=width)
        return [id for (id,) in found]

    def nearest_known(self, vector, width):
        return self.rows(NEAREST_KNOWN, vector=vector, width=width)[0]

    def known_nearest(self, id, vector):
        return [id for (id,) in self.rows(KNOWN_NEAREST, id=id, vector=vector)]

    def write(self, method, argument) -> None:
        try:
            method(argument)
        except Neo4jError as error:
            if error.is_retryable() or "conflict" in str(error.message).lower():
                raise Retry from error
            raise

    def write_one(self, row):
        self.write(super().write_one, row)

    def write_many(self, rows):
        self.write(super().write_many, rows)

    def close(self) -> None:
        self.session.close()


class NornicDB(System):
    name = "NornicDB"
    version = "1.5.6"
    kind = "server"
    client = "Bolt, neo4j 6.4.1 for Python"
    faster_client = "neo4j-rust-ext==6.4.1.0"
    loader = "batches of 1,000 rows with UNWIND over Bolt, after CREATE INDEX"
    defaults = "Commits are confirmed before the log is synced to disk, every 100 ms."
    sync = "option"
    synced = "NORNICDB_STRICT_DURABILITY=true"
    width = 10
    vectors = (
        "HNSW with M 16, efConstruction 100 and efSearch 50, the defaults. A Cypher search also "
        "compares every vector stored in a property, so it finds all of the nearest"
    )
    note = (
        "Its offline CSV importer is not part of the released images, so it is loaded over Bolt. "
        "A query result cache is on by default, so repeated reads are mostly answered from it."
    )

    with_vectors = False

    def convert_vectors(self, vectors, folder):
        self.with_vectors = True

    @contextmanager
    def running(self, folder, synced):
        options = ["-e", "NORNICDB_STRICT_DURABILITY=true"] if synced else []
        if self.with_vectors:  # the vector index takes this setting, 1024 by default
            options += ["-e", "NORNICDB_EMBEDDING_DIMENSIONS=128"]
        arm = platform.machine() in ("arm64", "aarch64")
        build, digest = IMAGES["arm64" if arm else "amd64"]
        image = f"timothyswt/nornicdb-{build}-headless:v{self.version}@sha256:{digest}"
        with container(image, *options, ports=(7687,)) as self.box:
            self.address = f"bolt://127.0.0.1:{port_of(self.box, 7687)}"
            self.reconnect()
            wait_until(lambda: self.driver.verify_connectivity() is None, 180)
            # The server says at its start when it syncs on a timer.
            assert ("batch sync: 100ms" in docker("logs", self.box)) is not synced
            yield
            self.driver.close()

    def reconnect(self):
        self.driver = GraphDatabase.driver(self.address)

    def load(self, people, knows):
        def send(session, query: str, path, numbers: tuple[str, ...]) -> None:
            with path.open() as content:
                for batch in batched(csv.DictReader(content), BATCH):
                    rows = [row | {key: int(row[key]) for key in numbers} for row in batch]
                    session.run(query, rows=rows).consume()

        with self.driver.session() as session:
            session.run(INDEX).consume()
            send(session, ADD_PEOPLE, people, ("id", "age"))
            send(session, ADD_KNOWS, knows, ("source", "target", "since"))

    def add_vectors(self, vectors):
        session = self.connect()
        count = 0
        for rows in rows_of(vectors, BATCH):
            count += len(rows)
            session.rows(
                "UNWIND $rows AS row MATCH (p:Person {id: row.id}) SET p.vector = row.vector",
                rows=rows,
            )
        session.rows(
            "CREATE VECTOR INDEX person_vector FOR (p:Person) ON (p.vector) OPTIONS "
            "{indexConfig: {`vector.dimensions`: 128, `vector.similarity_function`: 'cosine'}}"
        )
        session.rows("CALL db.awaitIndexes(600)")
        # The index says it is online, but its HNSW graph is built when the first search asks for
        # it, and every vector is compared until then. So that build is part of loading.
        session.nearest(rows[0]["vector"], self.width)
        built = re.compile(f"HNSW index created: .* vectors={count} ")
        wait_until(lambda: built.search(docker("logs", self.box)), 1200)
        session.close()

    def connect(self):
        return Session(self.driver)

    def disk(self):
        return size_inside(self.box, "/data")


SYSTEM = NornicDB
