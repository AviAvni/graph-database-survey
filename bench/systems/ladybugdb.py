# /// script
# requires-python = ">=3.12"
# dependencies = ["ladybug==0.24.1"]
# ///
"""LadybugDB, as a library inside the program."""

from contextlib import contextmanager

import ladybug

from bench.system import CYPHER, CypherClient, System, folder_size


class Connection(CypherClient):
    # The same questions. A SHORTEST pattern gives each person that can be reached once, so there
    # is no need to list every path first. LadybugDB has no shortestPath function.
    TEXT = CYPHER | {
        f"steps_{steps}": f"MATCH (a:Person {{id: $id}})-[:KNOWS* SHORTEST 1..{steps}]->(b:Person) "
        "WHERE b.id <> $id RETURN count(b), sum(b.id)"
        for steps in (2, 3)
    }
    TEXT["shortest_path"] = (
        "MATCH (a:Person {id: $source})-[r:KNOWS* SHORTEST]->(b:Person {id: $target}) "
        "RETURN length(r)"
    )

    def __init__(self, database: ladybug.Database):
        self.connection = ladybug.Connection(database)

    def rows(self, query: str, **parameters) -> list[list]:
        return self.connection.execute(query, parameters).get_all()

    def close(self) -> None:
        self.connection.close()


class LadybugDB(System):
    name = "LadybugDB"
    version = "0.24.1"
    kind = "embedded"
    client = "Python library, ladybug 0.24.1"
    loader = "COPY FROM, with the id as the primary key, which is indexed"
    defaults = "Every commit reaches the disk before it is confirmed."
    sync = "default"
    synced = "This is the default: the write-ahead log is synced at every commit."

    note = "Shortest paths look at most 30 steps far, the default limit."

    @contextmanager
    def running(self, folder, synced):
        self.folder = folder
        self.database = ladybug.Database(folder / "people")
        yield
        self.database.close()

    def load(self, people, knows):
        main = self.connect()
        main.rows(
            "CREATE NODE TABLE Person(id INT64, name STRING, age INT64, city STRING, "
            "PRIMARY KEY (id))"
        )
        main.rows("CREATE REL TABLE KNOWS(FROM Person TO Person, since INT64)")
        main.rows(f"COPY Person FROM '{people}' (header=true)")
        main.rows(f"COPY KNOWS FROM '{knows}' (header=true)")
        main.close()

    def connect(self):
        return Connection(self.database)

    def disk(self):
        main = self.connect()
        main.rows("CHECKPOINT")
        main.close()
        return folder_size(self.folder)


SYSTEM = LadybugDB
