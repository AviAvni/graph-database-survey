# /// script
# requires-python = ">=3.12"
# dependencies = ["grafeo==0.6.4"]
# ///
"""Grafeo, as a library inside the program."""

from contextlib import contextmanager

import grafeo

from bench.system import CypherClient, Retry, System, Unsupported, folder_size, rows_of, split

# Cypher's search procedure has no setting for the width of one search, the Python method has ef.
# It gives Grafeo's own node numbers, so one query turns those into people, by seeking them.
FOUND = "MATCH (p:Person) WHERE id(p) IN $found "
FOUND_KNOWN = FOUND + (
    "OPTIONAL MATCH (p)-[:KNOWS]->(f:Person) "
    "RETURN collect(DISTINCT p.id), count(DISTINCT f.id), sum(DISTINCT f.id)"
)
KNOWN_NEAREST = (
    "MATCH (a:Person {id: $id})-[:KNOWS*1..2]->(b:Person) WHERE b.id <> $id WITH DISTINCT b "
    "RETURN b.id ORDER BY cosine_similarity(b.vector, $vector) DESC LIMIT 10"
)


class Database(CypherClient):
    """Several threads can query one database at once, so all clients share it."""

    POKEC = {
        "path_adults": Unsupported(
            "Its shortest path search finds a path first and only then looks at the people on it."
        ),
    }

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

    def search(self, vector, width) -> list[int]:
        found = self.database.vector_search("Person", "vector", vector, 10, ef=width)
        return [node for node, _ in found]

    def nearest(self, vector, width):
        found = self.rows(FOUND + "RETURN p.id", found=self.search(vector, width))
        return [id for (id,) in found]

    def nearest_known(self, vector, width):
        return self.rows(FOUND_KNOWN, found=self.search(vector, width))[0]

    def known_nearest(self, id, vector):
        return [id for (id,) in self.rows(KNOWN_NEAREST, id=id, vector=vector)]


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

    width = 50
    vectors = "HNSW with M 16, efConstruction 128 and ef 50, the defaults"
    note = (
        "A vector search with its own width is a method of the library that gives internal node "
        "numbers, so a second query reads the people, or whom they know. Its limit of 30 seconds "
        "for a query is raised."
    )

    @contextmanager
    def running(self, folder, synced):
        self.folder = folder
        # It stops a query after 30 seconds by default. Only our limit should count.
        self.database = grafeo.GrafeoDB(str(folder / "people.grafeo"), query_timeout=1200)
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

    def add_vectors(self, vectors):
        for rows in rows_of(vectors, 1000):
            self.database.execute_cypher(
                "UNWIND $rows AS row MATCH (p:Person {id: row.id}) "
                "SET p.vector = vector(row.vector)",
                {"rows": rows},
            )
        self.database.create_vector_index("Person", "vector", dimensions=128, metric="cosine")

    def connect(self):
        return Database(self.database)

    def disk(self):
        self.database.wal_checkpoint()
        return folder_size(self.folder)


SYSTEM = Grafeo
