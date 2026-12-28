# /// script
# requires-python = ">=3.12"
# dependencies = ["kuzu==0.11.3"]
# ///
"""Kuzu, as a library inside the program."""

import threading
from contextlib import contextmanager

import kuzu

from bench.system import CYPHER, CypherClient, System, folder_size


class Connection(CypherClient):
    # The same questions. A SHORTEST pattern gives each person that can be reached once, so there
    # is no need to list every path first. Kuzu has no shortestPath function.
    TEXT = CYPHER | {
        f"steps_{steps}": f"MATCH (a:Person {{id: $id}})-[:KNOWS* SHORTEST 1..{steps}]->(b:Person) "
        "WHERE b.id <> $id RETURN count(b), sum(b.id)"
        for steps in (2, 3)
    }
    TEXT["shortest_path"] = (
        "MATCH (a:Person {id: $source})-[r:KNOWS* SHORTEST]->(b:Person {id: $target}) "
        "RETURN length(r)"
    )

    TEXT["write_single"] = CYPHER["write_single"].replace("{id: row.friend}", "{id: $friend}")

    def __init__(self, database: kuzu.Database, writing: threading.Lock):
        self.connection = kuzu.Connection(database)
        self.writing = writing

    def rows(self, query: str, **parameters) -> list[list]:
        # The library sends a small number as a narrower type than the id has, and then Kuzu reads
        # all people instead of using the index. It uses the index for a number in the text.
        for name in {"id", "source", "target", "friend"} & parameters.keys():
            query = query.replace(f"${name}", str(int(parameters.pop(name))))
        return self.connection.execute(query, parameters).get_all()

    # Kuzu allows one write transaction at a time and refuses a second one, so the program
    # that embeds it queues its writers.
    def write_one(self, row: dict) -> None:
        with self.writing:
            self.rows(self.TEXT["write_single"], friend=row["friend"], row=row)

    def write_many(self, rows: list[dict]) -> None:
        with self.writing:
            super().write_many(rows)

    def close(self) -> None:
        self.connection.close()


class Kuzu(System):
    name = "Kuzu"
    version = "0.11.3"
    kind = "embedded"
    client = "Python library, kuzu 0.11.3"
    loader = "COPY FROM, with the id as the primary key, which is indexed"
    defaults = "Every commit reaches the disk before it is confirmed."
    sync = "default"
    synced = "This is the default: the write-ahead log is synced at every commit."
    note = (
        "Kuzu allows one write transaction at a time, so the eight clients queue their writes. "
        "Shortest paths look at most 30 steps far, the default limit. The ids that a request "
        "starts from are part of the query text, because Kuzu does not use its index for numbers "
        "that its Python library sends as parameters."
    )

    @contextmanager
    def running(self, folder, synced):
        self.folder = folder
        self.database = kuzu.Database(folder / "people")
        self.writing = threading.Lock()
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
        return Connection(self.database, self.writing)

    def disk(self):
        main = self.connect()
        main.rows("CHECKPOINT")
        main.close()
        return folder_size(self.folder)


SYSTEM = Kuzu
