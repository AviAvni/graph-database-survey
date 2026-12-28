# /// script
# requires-python = ">=3.12"
# dependencies = ["issundb==0.1.0a31"]
# ///
"""IssunDB, as a library inside the program."""

import json
from contextlib import contextmanager

from issundb import IssunDB as Database

from bench.system import CypherClient, System, folder_size

# The import takes the layout that EXPORT DATABASE writes: a script and the files it names.
COPY = "".join(
    f"COPY {name} FROM '{name}.csv' WITH {{format: 'csv', header: true, delimiter: ','}};\n"
    for name in ("nodes", "edges")
)


class Graph(CypherClient):
    """One database that all threads share."""

    def __init__(self, database: Database):
        self.database = database

    def rows(self, query: str, **parameters) -> list[list]:
        found = json.loads(self.database.query(query, json.dumps(parameters)))
        return [record["values"] for record in found["records"]]

    def distance(self, source: int, target: int) -> int | None:
        """Cypher has no shortestPath here, and the procedure that does this takes internal ids
        only as constants or parameters, so they are fetched first."""
        [[first, last]] = self.rows(
            "MATCH (a:Person {id: $source}), (b:Person {id: $target}) RETURN id(a), id(b)",
            source=source,
            target=target,
        )
        [[steps]] = self.rows(
            "CALL issundb.shortestPath($first, $last) YIELD index RETURN max(index)",
            first=first,
            last=last,
        )
        return steps


class IssunDB(System):
    name = "IssunDB"
    version = "0.1.0-alpha.31"
    kind = "embedded"
    client = "Python library, issundb 0.1.0a31, queries in Cypher, results as JSON"
    loader = "IMPORT DATABASE, then CREATE INDEX and materialize_edge_statistics()"
    defaults = "Every commit reaches the disk before it is confirmed."
    sync = "default"
    synced = "This is the default: each commit is a synced LMDB commit."
    note = (
        "A shortest path takes two requests: one for the internal ids, one for the "
        "issundb.shortestPath procedure."
    )

    def convert(self, people, knows, folder):
        # The id is both the key that edges refer to and a property.
        with people.open() as source, (folder / "nodes.csv").open("w") as target:
            next(source)
            target.write("_id,_labels,id,name,age,city\n")
            for line in source:
                key = line.split(",", 1)[0]
                target.write(f"{key},Person,{line}")
        with knows.open() as source, (folder / "edges.csv").open("w") as target:
            next(source)
            target.write("_from,_to,_type,since\n")
            for line in source:
                first, last, since = line.split(",")
                target.write(f"{first},{last},KNOWS,{since}")
        (folder / "copy.cypher").write_text(COPY)
        return folder / "nodes.csv", folder / "edges.csv"

    @contextmanager
    def running(self, folder, synced):
        self.folder = folder
        # The default map size is a hard limit of 1 GB, to be set for the data that is expected.
        self.database = Database(str(folder), map_size_gb=16)
        yield

    def load(self, people, knows):
        self.database.query(f"IMPORT DATABASE '{people.parent}'")
        self.database.query("CREATE INDEX FOR (p:Person) ON (p.id)")
        # The documented warm-up of the planner's statistics. The bulk import does the others.
        self.database.materialize_edge_statistics()

    def connect(self):
        return Graph(self.database)

    def disk(self):
        return folder_size(self.folder)


SYSTEM = IssunDB
