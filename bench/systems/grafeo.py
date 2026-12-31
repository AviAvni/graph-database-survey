# /// script
# requires-python = ">=3.12"
# dependencies = ["grafeo==0.6.4"]
# ///
"""Grafeo, as a library inside the program."""

from contextlib import contextmanager

import grafeo

from bench.system import CypherClient, Retry, System, folder_size, split


class Database(CypherClient):
    """Several threads can query one database at once, so all clients share it."""

    def __init__(self, database: grafeo.GrafeoDB):
        self.database = database

    def rows(self, query: str, **parameters) -> list[list]:
        try:
            found = self.database.execute_cypher(query, parameters)
            return [list(row.values()) for row in found]
        except grafeo.GrafeoError as error:
            if "GRAFEO-T001" in str(error):  # a write conflict, to be tried again
                raise Retry from error
            raise


class Grafeo(System):
    name = "Grafeo"
    version = "0.6.4"
    kind = "embedded"
    client = "Python library, grafeo 0.6.4, queries in Cypher"
    loader = "load_nodes_csv and load_edges_csv, with CREATE INDEX between them"
    defaults = (
        "A confirmed commit is with the operating system and is synced to disk in batches, so a "
        "power loss can lose the latest ones."
    )
    sync = "none"
    synced = (
        "The Python library cannot change the sync mode; only the Rust library and the server can."
    )

    @contextmanager
    def running(self, folder, synced):
        self.folder = folder
        self.database = grafeo.GrafeoDB(str(folder / "people.grafeo"))
        yield
        self.database.close()

    def convert(self, people, knows, folder):
        """Each file is one transaction, whose writes are kept in memory until it commits."""
        return people, split(knows, folder)

    def load(self, people, knows):
        types = {"id": "int64", "name": "string", "age": "int64", "city": "string"}
        self.database.load_nodes_csv(people, "Person", key="id", types=types)
        self.database.execute_cypher("CREATE INDEX person_id FOR (p:Person) ON (p.id)")
        for part in sorted(knows.glob("knows-*.csv")):
            self.database.load_edges_csv(
                part,
                "KNOWS",
                source=("Person", "id", "source"),
                target=("Person", "id", "target"),
                types={"source": "int64", "target": "int64", "since": "int64"},
            )

    def connect(self):
        return Database(self.database)

    def disk(self):
        self.database.wal_checkpoint()
        return folder_size(self.folder)


SYSTEM = Grafeo
