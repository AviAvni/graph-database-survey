# /// script
# requires-python = ">=3.12"
# dependencies = ["falkordb==1.8.2", "falkordb-bulk-loader==1.2.0"]
# ///
"""FalkorDB. The survey's maintainer works on it."""

import sys
from contextlib import contextmanager
from pathlib import Path

from falkordb import FalkorDB as Connection

from bench.system import (
    CYPHER,
    CypherClient,
    System,
    container,
    docker,
    port_of,
    run,
    size_inside,
    with_header,
)
from probes.common import wait_until


class Graph(CypherClient):
    # The same question. FalkorDB takes shortestPath only in WITH and RETURN.
    TEXT = CYPHER | {
        "shortest_path": "MATCH (a:Person {id: $source}), (b:Person {id: $target}) "
        "RETURN length(shortestPath((a)-[:KNOWS*]->(b)))"
    }

    def __init__(self, port: int):
        self.connection = Connection(port=port)
        self.graph = self.connection.select_graph("people")

    def rows(self, query: str, **parameters) -> list[list]:
        return self.graph.query(query, parameters).result_set

    def close(self) -> None:
        self.connection.connection.close()


class FalkorDB(System):
    name = "FalkorDB"
    version = "6.4.0"
    kind = "server"
    client = "Redis protocol, falkordb 1.8.2 for Python"
    loader = "falkordb-bulk-loader 1.2.0, with its index option"
    defaults = "Commits are kept in memory and saved by periodic snapshots."
    sync = "option"
    synced = "appendonly yes, appendfsync always"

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
        run(
            loader, "people", "--server-url", f"redis://127.0.0.1:{self.port}", "--enforce-schema",
            "--id-type", "INTEGER", "--nodes", people, "--relations", knows, "--index", "Person:id",
        )  # fmt: skip

    def connect(self):
        return Graph(self.port)

    def disk(self):
        """After a snapshot, because the graph is otherwise only in memory."""
        docker("exec", self.box, "redis-cli", "SAVE")
        return size_inside(self.box, "/var/lib/falkordb/data")


SYSTEM = FalkorDB
