# /// script
# requires-python = ">=3.12"
# dependencies = ["neo4j==6.4.1"]
# ///
"""ArcadeDB, run as a server, with its queries written in openCypher."""

import base64
import json
import urllib.request
from contextlib import contextmanager

from neo4j import GraphDatabase
from neo4j.exceptions import Neo4jError

from bench.system import (
    CypherClient,
    Retry,
    System,
    container,
    port_of,
    rows_of,
    size_inside,
)
from probes.common import wait_until

LOGIN = ("root", "benchmark-password")
DATABASE = "people"
BOLT = "Bolt:com.arcadedb.bolt.BoltProtocolPlugin"

# The procedure that Neo4j has, with ArcadeDB's option for how wide one search is.
NEAREST = (
    "CALL db.index.vector.queryNodes('Person[vector]', 10, $vector, {efSearch: $width}) "
    "YIELD node AS p, score WITH p, score ORDER BY score DESC LIMIT 10 "
)
NEAREST_KNOWN = NEAREST + (
    "OPTIONAL MATCH (p)-[:KNOWS]->(f:Person) "
    "RETURN collect(DISTINCT p.id), count(DISTINCT f.id), sum(DISTINCT f.id)"
)
KNOWN_NEAREST = (
    "MATCH (a:Person {id: $id})-[:KNOWS*1..2]->(b:Person) WHERE b.id <> $id WITH DISTINCT b "
    "RETURN b.id ORDER BY vector.cosineSimilarity(b.vector, $vector) DESC LIMIT 10"
)


class Session(CypherClient):
    def __init__(self, driver):
        self.session = driver.session(database=DATABASE)

    def rows(self, query: str, **parameters) -> list[list]:
        return [record.values() for record in self.session.run(query, parameters)]

    def write(self, method, argument) -> None:
        try:
            method(argument)
        except Neo4jError as error:
            # Another transaction changed the same record first: the documentation says to retry.
            if "ConcurrentModification" in f"{error.code} {error.message}":
                raise Retry from error
            raise

    def write_one(self, row):
        self.write(super().write_one, row)

    def write_many(self, rows):
        self.write(super().write_many, rows)

    def nearest(self, vector, width):
        found = self.rows(NEAREST + "RETURN p.id", vector=vector, width=width)
        return [id for (id,) in found]

    def nearest_known(self, vector, width):
        return self.rows(NEAREST_KNOWN, vector=vector, width=width)[0]

    def known_nearest(self, id, vector):
        return [id for (id,) in self.rows(KNOWN_NEAREST, id=id, vector=vector)]

    def close(self) -> None:
        self.session.close()


class ArcadeDB(System):
    name = "ArcadeDB"
    version = "26.12.1"
    kind = "server"
    client = "Bolt, neo4j 6.4.1 for Python"
    faster_client = "neo4j-rust-ext==6.4.1.0"
    loader = "the HTTP batch import endpoint, then CREATE INDEX"
    defaults = "Commits reach the operating system but are not flushed to disk before confirmation."
    sync = "option"
    synced = "arcadedb.txWalFlush=1"
    width = 100
    vectors = (
        "LSM_VECTOR, an HNSW graph, with maxConnections 32, beamWidth 100, efSearch 100 and no "
        "quantization, the defaults"
    )

    def convert(self, people, knows, folder):
        """One file for the batch endpoint: the vertices, a line of dashes, then the edges."""
        batch = folder / "batch.csv"
        with batch.open("w") as new:
            with people.open() as old:
                next(old)
                new.write("@type,@class,@id,id,name,age,city\n")
                new.writelines(f"vertex,Person,{line.split(',', 1)[0]},{line}" for line in old)
            with knows.open() as old:
                next(old)
                new.write("---\n@type,@class,@from,@to,since\n")
                new.writelines(f"edge,KNOWS,{line}" for line in old)
        return batch, batch

    @contextmanager
    def running(self, folder, synced):
        self.synced_now = synced
        java = f"-Darcadedb.server.rootPassword={LOGIN[1]} -Darcadedb.server.plugins={BOLT}"
        # A request may have 100 MB by default, and the large graph is sent in one that has more.
        java += " -Darcadedb.server.httpBodyContentMaxSize=-1"
        if synced:
            java += " -Darcadedb.txWalFlush=1"
        options = ["-e", f"JAVA_OPTS={java}"]
        image = f"arcadedata/arcadedb:{self.version}"
        with container(image, *options, ports=(2480, 7687)) as self.box:
            self.http = f"http://127.0.0.1:{port_of(self.box, 2480)}"
            wait_until(lambda: self.request("/api/v1/server"), 180)
            yield

    def request(self, path: str, body=None, kind="application/json", size=None) -> dict:
        token = base64.b64encode(":".join(LOGIN).encode()).decode()
        headers = {"Authorization": f"Basic {token}", "Content-Type": kind}
        if size:
            headers["Content-Length"] = str(size)
        request = urllib.request.Request(self.http + path, body, headers)
        with urllib.request.urlopen(request, timeout=1300) as reply:
            return json.load(reply)

    def command(self, path: str, command: str) -> list:
        body = json.dumps({"language": "sql", "command": command}).encode()
        return self.request(path, body).get("result")

    def sql(self, command: str) -> list:
        return self.command(f"/api/v1/command/{DATABASE}", command)

    def load(self, batch, _):
        self.command("/api/v1/server", f"create database {DATABASE}")
        [database] = self.sql("SELECT FROM schema:database")
        settings = {setting["key"]: setting["value"] for setting in database["settings"]}
        assert int(settings["arcadedb.txWalFlush"]) == int(self.synced_now), settings
        for statement in (
            "CREATE VERTEX TYPE Person",
            "CREATE PROPERTY Person.id LONG",
            "CREATE PROPERTY Person.name STRING",
            "CREATE PROPERTY Person.age INTEGER",
            "CREATE PROPERTY Person.city STRING",
            "CREATE EDGE TYPE KNOWS",
            "CREATE PROPERTY KNOWS.since INTEGER",
        ):
            self.sql(statement)
        # The endpoint skips the write-ahead log unless asked, so nothing would be synced.
        path = f"/api/v1/batch/{DATABASE}" + ("?wal=true" if self.synced_now else "")
        with batch.open("rb") as content:
            self.request(path, content, "text/csv", batch.stat().st_size)
        self.sql("CREATE INDEX ON Person (id) UNIQUE")
        self.address = f"bolt://127.0.0.1:{port_of(self.box, 7687)}"
        self.reconnect()

    def add_vectors(self, vectors):
        self.sql("CREATE PROPERTY Person.vector ARRAY_OF_FLOATS")
        session = self.connect()
        for rows in rows_of(vectors, 1000):
            session.rows(
                "UNWIND $rows AS row MATCH (p:Person {id: row.id}) SET p.vector = row.vector",
                rows=rows,
            )
        session.close()
        # The statement builds the whole graph of the index before it returns.
        self.sql(
            "CREATE INDEX ON Person (vector) LSM_VECTOR "
            'METADATA {"dimensions": 128, "similarity": "COSINE"}'
        )

    def reconnect(self):
        self.driver = GraphDatabase.driver(
            self.address, auth=LOGIN, notifications_min_severity="OFF"
        )

    def connect(self):
        return Session(self.driver)

    def disk(self):
        return size_inside(self.box, "/home/arcadedb/databases")


SYSTEM = ArcadeDB
