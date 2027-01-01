# /// script
# requires-python = ">=3.12"
# dependencies = ["relate-db==1.7.0"]
# ///
"""Relate, as a library inside the program."""

import os
import platform
from contextlib import contextmanager

import relate

from bench.system import CypherClient, System, Turns, folder_size, rows_of, run, with_header
from probes.common import download

BUILDS = {
    "x86_64": ("amd64", "9568b11f59f7755b77d0d4cb631d221cddedec65c47a3e3d287fa5d2dd5ca1e1"),
    "aarch64": ("arm64", "92b8f4236cc878a214eee591e9c483e9b78ca74d15d32ebbe9e27c11af8c7024"),
}
os.environ |= {"DO_NOT_TRACK": "1", "RELATE_TELEMETRY": "0"}

# The index has no setting for one search. It keeps 24 times LIMIT candidates by their one-bit
# codes and compares those exactly, so asking for more people is what searches more widely.
NEAREST = (
    "MATCH (p:Person) SEARCH p IN (VECTOR INDEX person_vector FOR $vector LIMIT $width) "
    "SCORE AS score WITH p, score ORDER BY score DESC LIMIT 10 "
)
NEAREST_KNOWN = NEAREST + (
    "OPTIONAL MATCH (p)-[:KNOWS]->(f:Person) "
    "RETURN collect(DISTINCT p.id), count(DISTINCT f.id), sum(DISTINCT f.id)"
)
KNOWN_NEAREST = (
    "MATCH (a:Person {id: $id})-[:KNOWS*1..2]->(b:Person) WHERE b.id <> $id WITH DISTINCT b "
    "RETURN b.id ORDER BY vector.similarity.cosine(b.vector, $vector) DESC LIMIT 10"
)


# With shortestPath, it looks at all other paths when the shortest one has somebody too young on it.
PATH_ADULTS = (
    "MATCH p = SHORTEST 1 (a:Person {id: $source}) "
    "((x)-[:KNOWS]->(y) WHERE x.age >= 18 AND y.age >= 18){1,15} (b:Person {id: $target}) "
    "RETURN [n IN nodes(p) | n.id]"
)


class Connection(CypherClient):
    POKEC = {"path_adults": PATH_ADULTS}

    def __init__(self, store: str):
        self.connection = relate.connect(store)

    def rows(self, query: str, **parameters) -> list[list]:
        found = self.connection.execute(query, parameters)
        return [list(dict(row).values()) for row in found]

    def nearest(self, vector, width):
        found = self.rows(NEAREST + "RETURN p.id", vector=vector, width=width)
        return [id for (id,) in found]

    def nearest_known(self, vector, width):
        return self.rows(NEAREST_KNOWN, vector=vector, width=width)[0]

    def known_nearest(self, id, vector):
        return [id for (id,) in self.rows(KNOWN_NEAREST, id=id, vector=vector)]


class Relate(System):
    name = "Relate"
    version = "1.7.0"
    kind = "embedded"
    client = "Python library, relate-db 1.7.0"
    loader = "relate import, which also creates the index"
    defaults = "Every commit reaches the disk before it is confirmed."
    note = "The library allows one connection and one thread, so the eight clients take turns."
    sync = "default"
    synced = "Durability mode full, which is the default."
    width = 10
    vectors = (
        "a flat index without a graph, which scans one-bit codes of all vectors and compares "
        "24 times as many as asked for exactly, the default"
    )

    def convert(self, people, knows, folder):
        return (
            with_header(
                people, folder / "Person.csv", "id:ID(Person),name:string,age:int,city:string"
            ),
            with_header(knows, folder / "KNOWS.csv", ":START_ID(Person),:END_ID(Person),since:int"),
        )

    @contextmanager
    def running(self, folder, synced):
        build, checksum = BUILDS[platform.machine()]
        address = f"https://github.com/relatedb/relate/releases/download/v{self.version}"
        self.program = download(f"{address}/relate-linux-{build}", checksum)
        self.folder = folder
        self.store = str(folder / "people")
        yield

    def load(self, people, knows):
        files = ["--nodes", f"Person={people}", "--relationships", f"KNOWS={knows}"]
        run(self.program, "import", "-d", self.store, *files)
        self.main = Connection(self.store)  # a store can be opened only once
        # The importer has already created an index on the id.
        indexes = self.main.rows("SHOW INDEXES YIELD labelsOrTypes, properties")
        assert [["Person"], ["id"]] in indexes, indexes

    def add_vectors(self, vectors):
        for rows in rows_of(vectors, 1000):
            self.main.rows(
                "UNWIND $rows AS row MATCH (p:Person {id: row.id}) "
                "SET p.vector = vector(row.vector, 128, FLOAT32)",
                rows=rows,
            )
        self.main.rows(
            "CREATE VECTOR INDEX person_vector FOR (p:Person) ON (p.vector) OPTIONS "
            "{indexConfig: {`vector.dimensions`: 128, `vector.similarity_function`: 'cosine'}}"
        )
        self.main.rows("CALL db.awaitIndexes(600)")
        # The one-bit codes are made for the first search, so that is part of loading.
        self.main.nearest(rows[0]["vector"], self.width)

    def connect(self):
        return self.main

    @contextmanager
    def many_clients(self):
        self.main.connection.close()
        shared = Turns(lambda: Connection(self.store))
        yield lambda: shared
        shared.thread.submit(shared.client.connection.close).result()
        self.main = Connection(self.store)

    def disk(self):
        return folder_size(self.folder)


SYSTEM = Relate
