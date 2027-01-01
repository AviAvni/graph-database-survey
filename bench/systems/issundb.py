# /// script
# requires-python = ">=3.12"
# dependencies = ["issundb==0.1.0a31"]
# ///
"""IssunDB, as a library inside the program."""

import json
from contextlib import contextmanager

from issundb import IssunDB as Database

from bench.pokec import ALL_PATHS
from bench.system import CypherClient, System, Unsupported, folder_size, rows_of

# The import takes the layout that EXPORT DATABASE writes: a script and the files it names.
COPY = "".join(
    f"COPY {name} FROM '{name}.csv' WITH {{format: 'csv', header: true, delimiter: ','}};\n"
    for name in ("nodes", "edges")
)
# An ascending ORDER BY vector_dist() with a LIMIT, directly over the label, is one search of the
# HNSW index. It has no setting for one search, so it is asked for `width` people.
NEAREST = "MATCH (n:Person) RETURN n.id ORDER BY vector_dist(n, $q) LIMIT {width}"
# With more clauses after it, the same ORDER BY is not answered by the index, so this is a second
# query. Written in other ways, such as with p.id IN $ids, it reads all people.
KNOWN_OF = (
    "UNWIND $ids AS id MATCH (p:Person {id: id}) MATCH (p)-[:KNOWS]->(f) "
    "RETURN count(DISTINCT f.id), sum(DISTINCT f.id)"
)
KNOWN_NEAREST = (
    "MATCH (a:Person {id: $id})-[:KNOWS*1..2]->(b:Person) WHERE b.id <> $id WITH DISTINCT b "
    "RETURN b.id ORDER BY vector_dist(b, $q) LIMIT 10"
)


ENDS = "MATCH (a:Person {id: $source}), (b:Person {id: $target}) RETURN id(a), id(b)"
PATH = (
    "CALL issundb.shortestPath($first, $last) YIELD index, nodeId "
    "MATCH (n:Person) WHERE id(n) = nodeId WITH n.id AS id, index ORDER BY index "
    "WITH collect(id) AS ids WHERE size(ids) > 0 AND size(ids) <= 16 RETURN ids"
)


class Graph(CypherClient):
    """One database that all threads share."""

    POKEC = {
        "path_adults": Unsupported(
            "Its shortest path search has no condition on the people along the way."
        ),
        "all_paths": ALL_PATHS,
    }

    def __init__(self, database: Database):
        self.database = database

    def rows(self, query: str, **parameters) -> list[list]:
        found = json.loads(self.database.query(query, json.dumps(parameters)))
        return [record["values"] for record in found["records"]]

    def nearest(self, vector, width):
        return [id for (id,) in self.rows(NEAREST.format(width=width), q=vector)][:10]

    def nearest_known(self, vector, width):
        ids = self.nearest(vector, width)
        [[count, total]] = self.rows(KNOWN_OF, ids=ids)
        return [ids, count, total or 0]

    def known_nearest(self, id, vector):
        return [id for (id,) in self.rows(KNOWN_NEAREST, id=id, q=vector)]

    def pokec(self, id, given):
        if id != "path":
            return super().pokec(id, given)
        [[first, last]] = self.rows(ENDS, **given)
        return self.rows(PATH, first=first, last=last)

    def distance(self, source: int, target: int) -> int | None:
        """Cypher has no shortestPath here, and the procedure that does this takes internal ids
        only as constants or parameters, so they are fetched first."""
        [[first, last]] = self.rows(ENDS, source=source, target=target)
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
        "issundb.shortestPath procedure. A vector search followed by the people whom the found "
        "ones know is two queries, because one query would not use the index. Vectors are added "
        "one at a time, and so one commit each, with upsert_vector."
    )
    width = 10
    vectors = (
        "HNSW of usearch 2.25.3, kept in memory, with connectivity 16, expansion_add 128 and "
        "expansion_search 64, the defaults, and float32"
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

    def add_vectors(self, vectors):
        # Cosine and float32 are the defaults. Vectors are given by the internal ids.
        self.database.configure_vector_index(metric="cosine")
        ids = dict(self.connect().rows("MATCH (p:Person) RETURN p.id, id(p)"))
        for rows in rows_of(vectors, 1000):
            for row in rows:
                self.database.upsert_vector(ids[row["id"]], row["vector"])

    def connect(self):
        return Graph(self.database)

    def disk(self):
        return folder_size(self.folder)


SYSTEM = IssunDB
