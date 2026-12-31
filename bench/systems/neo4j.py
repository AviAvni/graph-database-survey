# /// script
# requires-python = ">=3.12"
# dependencies = ["neo4j==6.4.1"]
# ///
"""Neo4j Community Edition."""

from contextlib import contextmanager

from neo4j import GraphDatabase

from bench.system import CypherClient, System, container, docker, port_of, size_inside, with_header
from probes.common import wait_until

LOGIN = ("neo4j", "benchmark")

# The index has no width of its own, so it is asked for more people than the ten that are kept.
NEAREST = (
    "CYPHER 25 MATCH (p:Person) "
    "SEARCH p IN (VECTOR INDEX person_vector FOR $vector LIMIT $width) SCORE AS score "
    "WITH p, score ORDER BY score DESC LIMIT 10 "
)
NEAREST_KNOWN = NEAREST + (
    "OPTIONAL MATCH (p)-[:KNOWS]->(f:Person) "
    "RETURN collect(DISTINCT p.id), count(DISTINCT f.id), sum(DISTINCT f.id)"
)
KNOWN_NEAREST = (
    "MATCH (a:Person {id: $id})-[:KNOWS*1..2]->(b:Person) WHERE b.id <> $id WITH DISTINCT b "
    "RETURN b.id ORDER BY vector.similarity.cosine(b.vector, $vector) DESC LIMIT 10"
)


class Session(CypherClient):
    def __init__(self, driver):
        self.session = driver.session()

    def rows(self, query: str, **parameters) -> list[list]:
        return [record.values() for record in self.session.run(query, parameters)]

    def nearest(self, vector, width):
        found = self.rows(NEAREST + "RETURN p.id", vector=vector, width=width)
        return [id for (id,) in found]

    def nearest_known(self, vector, width):
        return self.rows(NEAREST_KNOWN, vector=vector, width=width)[0]

    def known_nearest(self, id, vector):
        return [id for (id,) in self.rows(KNOWN_NEAREST, id=id, vector=vector)]

    def close(self) -> None:
        self.session.close()


class Neo4j(System):
    name = "Neo4j"
    version = "2026.11.0"
    kind = "server"
    client = "Bolt, neo4j 6.4.1 for Python"
    faster_client = "neo4j-rust-ext==6.4.1.0"
    loader = "neo4j-admin database import, then CREATE INDEX"
    defaults = "Every commit reaches the disk before it is confirmed."
    sync = "default"
    synced = "This is the default."
    width = 10
    vectors = "HNSW with m 16, ef_construction 100 and binary quantization, the defaults"

    def convert(self, people, knows, folder):
        folder.chmod(0o755)
        self.files = folder
        return (
            with_header(people, folder / "people.csv", "id:ID{id-type: long},name,age:long,city"),
            with_header(knows, folder / "knows.csv", ":START_ID,:END_ID,since:long"),
        )

    def convert_vectors(self, vectors, folder):
        people = folder / "people.csv"
        plain = people.rename(folder / "plain.csv")
        with plain.open() as old, vectors.open() as added, people.open("w") as new:
            header = "vector:vector{coordinateType:float,dimensions:128}"
            new.write(f'{old.readline().rstrip()},"{header}"\n')
            for person, vector in zip(old, added, strict=True):
                new.write(f"{person.rstrip()},{vector.replace(',', ';')}")
        people.chmod(0o644)

    @contextmanager
    def running(self, folder, synced):
        options = ["-v", f"{self.files}:/files:ro"]
        options += ["-e", "NEO4J_dbms_usage__report_enabled=false"]
        # The import tool needs a database that is not in use, so the server starts afterwards.
        waiting = (
            "bash",
            "-c",
            "until [ -e /tmp/loaded ]; do sleep 0.05; done; exec neo4j console",
        )
        image = f"neo4j:{self.version}"
        with container(image, *options, ports=(7687,), command=waiting) as self.box:
            wait_until(lambda: docker("exec", self.box, "neo4j", "--version") != "")
            docker("exec", self.box, "neo4j-admin", "dbms", "set-initial-password", LOGIN[1])
            yield

    def load(self, people, knows):
        docker(
            "exec", self.box, "neo4j-admin", "database", "import", "full", "neo4j",
            "--overwrite-destination", "--id-type=integer",
            "--nodes=Person=/files/people.csv", "--relationships=KNOWS=/files/knows.csv",
        )  # fmt: skip
        docker("exec", self.box, "chown", "-R", "neo4j:neo4j", "/data")
        docker("exec", self.box, "touch", "/tmp/loaded")
        self.address = f"bolt://127.0.0.1:{port_of(self.box, 7687)}"
        self.after_fork()
        wait_until(lambda: self.driver.verify_connectivity() is None, 180)
        self.driver.execute_query("CREATE INDEX person_id FOR (p:Person) ON (p.id)")
        self.driver.execute_query("CALL db.awaitIndexes(600)")

    def add_vectors(self, vectors):  # they were imported with the people
        self.driver.execute_query(
            "CREATE VECTOR INDEX person_vector FOR (p:Person) ON p.vector OPTIONS {indexConfig: "
            "{`vector.dimensions`: 128, `vector.similarity_function`: 'cosine'}}"
        )
        self.driver.execute_query("CALL db.awaitIndexes(1200)")

    def after_fork(self):
        self.driver = GraphDatabase.driver(
            self.address, auth=LOGIN, notifications_min_severity="OFF"
        )

    def connect(self):
        return Session(self.driver)

    def disk(self):
        return size_inside(self.box, "/data")


SYSTEM = Neo4j
