# /// script
# requires-python = ">=3.12"
# dependencies = ["ladybug==0.24.1"]
# ///
"""LadybugDB, as a library inside the program."""

from contextlib import contextmanager

import ladybug

from bench.pokec import CYPHER as CYPHER_OF
from bench.pokec import LONG, each_once
from bench.system import CYPHER, CypherClient, System, Unsupported, folder_size

NEAREST = (
    "CALL QUERY_VECTOR_INDEX('Person', 'person_vector', $vector, 10, "
    "efs := {width}) WITH node AS p, distance ORDER BY distance LIMIT 10 "
)
NEAREST_KNOWN = NEAREST + (
    "OPTIONAL MATCH (p)-[:KNOWS]->(f:Person) "
    "RETURN collect(DISTINCT p.id), count(DISTINCT f.id), sum(DISTINCT f.id)"
)
KNOWN_NEAREST = (
    "MATCH (a:Person {id: $id})-[:KNOWS* SHORTEST 1..2]->(b:Person) WHERE b.id <> $id "
    "RETURN b.id ORDER BY array_cosine_similarity(b.vector, CAST($vector, 'FLOAT[128]')) DESC "
    "LIMIT 10"
)


# In a SHORTEST pattern the filter on n is for the people between the two ends.
PATH = (
    "MATCH p = (a:Person {{id: $source}})-[:KNOWS* {}]->(b:Person {{id: $target}}) {}"
    "RETURN list_transform(nodes(p), n -> n.id)"
)
ONE_LABEL = Unsupported("A node has exactly one label here, and this needs seven.")
NO_LABEL = Unsupported("Every node needs a label and a key here, and this node has neither.")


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

    # A path may use a relationship twice here, unless the query forbids it.
    POKEC = {id: each_once(id) for id in LONG} | {
        "path": PATH.format("SHORTEST 1..15", ""),
        "path_adults": PATH.format(
            "SHORTEST 1..15 (r, n | WHERE n.age >= 18)", "WHERE a.age >= 18 AND b.age >= 18 "
        ),
        "all_paths": PATH.format("ALL SHORTEST 1..2", ""),
        "add_empty": NO_LABEL,
        "add_big": ONE_LABEL,
        "add_100_big": ONE_LABEL,
        "add_pattern": NO_LABEL,
        "add_friend": CYPHER_OF["add_friend"].replace("type(e)", "label(e)"),
    }

    def __init__(self, database: ladybug.Database):
        self.connection = ladybug.Connection(database)

    def rows(self, query: str, **parameters) -> list[list]:
        return self.connection.execute(query, parameters).get_all()

    def nearest(self, vector, width):
        found = self.rows(NEAREST.format(width=width) + "RETURN p.id", vector=vector)
        return [id for (id,) in found]

    def nearest_known(self, vector, width):
        return self.rows(NEAREST_KNOWN.format(width=width), vector=vector)[0]

    def known_nearest(self, id, vector):
        return [id for (id,) in self.rows(KNOWN_NEAREST, id=id, vector=vector)]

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

    width = 200
    vectors = "HNSW with mu 30, ml 60 and efc 200, the defaults"

    with_vectors = None  # the file with people and vectors, if there is one

    note = "Shortest paths look at most 30 steps far, the default limit."

    def convert_vectors(self, vectors, folder):
        """COPY fills all columns of a new table at once, so the vectors go next to the people."""
        self.with_vectors = folder / "people.csv"
        people = vectors.with_name("people.csv")
        with people.open() as old, vectors.open() as added, self.with_vectors.open("w") as new:
            new.write(f"{old.readline().rstrip()},vector\n")
            for person, vector in zip(old, added, strict=True):
                new.write(f'{person.rstrip()},"[{vector.rstrip()}]"\n')

    @contextmanager
    def running(self, folder, synced):
        self.folder = folder
        self.database = ladybug.Database(folder / "people")
        yield
        self.database.close()

    def load(self, people, knows):
        main = self.connect()
        vector = "vector FLOAT[128], " if self.with_vectors else ""
        main.rows(
            "CREATE NODE TABLE Person(id INT64, name STRING, age INT64, city STRING, "
            f"{vector}PRIMARY KEY (id))"
        )
        main.rows("CREATE REL TABLE KNOWS(FROM Person TO Person, since INT64)")
        main.rows(f"COPY Person FROM '{self.with_vectors or people}' (header=true)")
        main.rows(f"COPY KNOWS FROM '{knows}' (header=true)")
        main.close()

    def add_vectors(self, vectors):  # they were loaded with the people
        main = self.connect()
        main.rows("INSTALL vector")
        main.rows("LOAD vector")
        main.rows(
            "CALL CREATE_VECTOR_INDEX('Person', 'person_vector', 'vector', metric := 'cosine')"
        )
        main.close()

    def prepare_writes(self):
        client = self.connect()
        client.rows("CREATE NODE TABLE Guest (id INT64 PRIMARY KEY)")
        client.rows("CREATE REL TABLE VISITS (FROM Person TO Person)")
        client.rows("CREATE REL TABLE CALLS (FROM Person TO Person)")
        client.rows("ALTER TABLE Person ADD extra INT64")
        client.close()

    def connect(self):
        return Connection(self.database)

    def disk(self):
        main = self.connect()
        main.rows("CHECKPOINT")
        main.close()
        return folder_size(self.folder)


SYSTEM = LadybugDB
