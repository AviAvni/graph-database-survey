# /// script
# requires-python = ">=3.12"
# dependencies = ["kuzu==0.11.3"]
# ///
"""Kuzu, as a library inside the program."""

import threading
from contextlib import contextmanager

import kuzu

from bench.pokec import CYPHER as CYPHER_OF
from bench.pokec import LONG, each_once
from bench.system import CYPHER, CypherClient, System, Unsupported, folder_size

# efs is how many candidates the search looks at.
NEAREST = (
    "CALL QUERY_VECTOR_INDEX('Person', 'person_vector', $vector, 10, "
    "efs := {width}) WITH node AS p, distance ORDER BY distance LIMIT 10 "
)
# As one query with the search, this reads every relationship, which takes 251 ms on the medium
# graph. The two queries take 6.
KNOWN_OF = (
    "MATCH (p:Person)-[:KNOWS]->(f:Person) WHERE p.id IN $ids "
    "RETURN count(DISTINCT f.id), sum(DISTINCT f.id)"
)
KNOWN_NEAREST = (
    "MATCH (a:Person {id: $id})-[:KNOWS* SHORTEST 1..2]->(b:Person) WHERE b.id <> $id "
    "RETURN b.id ORDER BY array_cosine_similarity(b.vector, CAST($vector, 'FLOAT[128]')) DESC "
    "LIMIT 10"
)


PATH = (
    "MATCH p = (a:Person {{id: $source}})-[:KNOWS* {}]->(b:Person {{id: $target}}) "
    "RETURN list_transform(nodes(p), n -> n.id)"
)
ONE_LABEL = Unsupported("A node has exactly one label here, and this needs seven.")
NO_LABEL = Unsupported("Every node needs a label and a key here, and this node has neither.")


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

    # A path may use a relationship twice here, unless the query forbids it.
    POKEC = {id: each_once(id) for id in LONG} | {
        "path": PATH.format("SHORTEST 1..15"),
        # Its filter on n in a SHORTEST pattern does this, and so misses many paths.
        "path_adults": Unsupported(
            "Its shortest path search finds a path first and only then looks at the people on it."
        ),
        "all_paths": PATH.format("ALL SHORTEST 1..2"),
        "add_empty": NO_LABEL,
        "add_big": ONE_LABEL,
        "add_100_big": ONE_LABEL,
        "add_pattern": NO_LABEL,
        "add_friend": CYPHER_OF["add_friend"].replace("type(e)", "label(e)"),
    }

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

    def nearest(self, vector, width):
        found = self.rows(NEAREST.format(width=width) + "RETURN p.id", vector=vector)
        return [id for (id,) in found]

    def nearest_known(self, vector, width):
        ids = self.nearest(vector, width)
        [known] = self.rows(KNOWN_OF, ids=ids)
        return [ids, *known]

    def known_nearest(self, id, vector):
        return [id for (id,) in self.rows(KNOWN_NEAREST, id=id, vector=vector)]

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
    width = 200
    vectors = "HNSW with mu 30, ml 60, efc 200 and efs 200, the defaults"
    with_vectors = None  # the file with people and vectors, if there is one
    note = (
        "Kuzu allows one write transaction at a time, so the eight clients queue their writes. "
        "A vector search followed by the people whom the found ones know is two queries, because "
        "one query would read every relationship. "
        "Shortest paths look at most 30 steps far, the default limit. The ids that a request "
        "starts from are part of the query text, because Kuzu does not use its index for numbers "
        "that its Python library sends as parameters."
    )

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
        self.database = kuzu.Database(folder / "people")
        self.writing = threading.Lock()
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
        # The vector extension is part of the library since 0.11.3, so nothing is installed.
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
        return Connection(self.database, self.writing)

    def disk(self):
        main = self.connect()
        main.rows("CHECKPOINT")
        main.close()
        return folder_size(self.folder)


SYSTEM = Kuzu
