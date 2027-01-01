# /// script
# requires-python = ">=3.12"
# dependencies = ["neo4j==5.28.2"]
# ///
"""TuGraph. The image is amd64 only."""

import json
import math
import re
from contextlib import contextmanager

from neo4j import GraphDatabase

from bench.system import (
    CypherClient,
    System,
    Unsupported,
    container,
    docker,
    port_of,
    rows_of,
    size_inside,
)
from probes.common import wait_until

IMAGE = (
    "tugraph/tugraph-runtime-centos7:4.5.2"
    "@sha256:b1b0ecc39a580a7cbdac7b4b7ce35f6a92f0981254d314bc1c0a50ca71d4df0d"
)
LOGIN = ("admin", "73@TuGraph")  # the image's published first password
DATA = "/var/lib/lgraph/data"


def person(*properties: str) -> list[dict]:
    return [{"name": name, "type": "STRING" if name in ("name", "city") else "INT64"}
            for name in properties]  # fmt: skip


# The configuration of lgraph_import. The primary field is the unique index on the id.
IMPORT = {
    "schema": [
        {"label": "Person", "type": "VERTEX", "primary": "id",
         "properties": person("id", "name", "age", "city")},
        {"label": "KNOWS", "type": "EDGE", "constraints": [["Person", "Person"]],
         "properties": person("since")},
    ],
    "files": [
        {"path": "/files/people.csv", "format": "CSV", "header": 1, "label": "Person",
         "columns": ["id", "name", "age", "city"]},
        {"path": "/files/knows.csv", "format": "CSV", "header": 1, "label": "KNOWS",
         "SRC_ID": "Person", "DST_ID": "Person", "columns": ["SRC_ID", "DST_ID", "since"]},
    ],
}  # fmt: skip

# The index knows the L2 and inner product distances, not cosine. So the vectors are stored with
# length 1, and then the nearest by L2 distance are the nearest by cosine distance.
NEAREST = (
    "CALL db.vertexVectorKnnSearch('Person', 'vector', $vector, "
    "{top_k: 10, hnsw_ef_search: $width}) YIELD node WITH node AS p "
)
# TuGraph's sum(DISTINCT) adds up repeated values too, so the list is made distinct before the sum.
NEAREST_KNOWN = NEAREST + (
    "OPTIONAL MATCH (p)-[:KNOWS]->(f:Person) "
    "WITH collect(DISTINCT p.id) AS found, collect(DISTINCT f.id) AS known "
    "UNWIND known AS k RETURN found, count(k), sum(k)"
)


def unit(vector: list[float]) -> list[float]:
    length = math.hypot(*vector)
    return [part / length for part in vector]


ONE_LABEL = Unsupported("A node has exactly one label here, and this needs seven.")
NO_LABEL = Unsupported("Every node needs a label and a key here, and this node has neither.")


SHORT = "(a:Person {id: $source})-[:KNOWS*1..2]->(b:Person {id: $target})"
PATH = (
    "MATCH (a:Person {id: $source}), (b:Person {id: $target}) CALL algo.shortestPath(a, b, "
    "{direction: 'PointingRight', relationshipQuery: 'KNOWS', maxHops: 15}) "
    "YIELD nodeCount, path RETURN path"
)


class Session(CypherClient):
    POKEC = {
        "path_adults": Unsupported(
            "Its shortest path search has no condition on the people along the way."
        ),
        # algo.allShortestPaths follows relationships both ways and has no setting for that.
        "all_paths": f"MATCH p = {SHORT} WITH min(length(p)) AS least "
        f"MATCH q = {SHORT} WHERE length(q) = least RETURN q",
        "add_empty": NO_LABEL,
        "add_big": ONE_LABEL,
        "add_100_big": ONE_LABEL,
        "add_pattern": NO_LABEL,
    }

    def __init__(self, driver):
        self.session = driver.session(database="default")

    def rows(self, query: str, **parameters) -> list[list]:
        return [record.values() for record in self.session.run(query, parameters)]

    def pokec(self, id, given):
        if id == "path":
            # The procedure gives a path as a text with TuGraph's own ids, so the people's ids are
            # fetched with a second request.
            [[text]] = self.rows(PATH, **given)
            inner = [int(number) for number in re.findall(r"V\[(\d+)\]", text)]
            ids = dict(self.rows("MATCH (n) WHERE id(n) IN $inner RETURN id(n), n.id", inner=inner))
            return [[[ids[number] for number in inner]]] if len(inner) > 1 else []
        rows = super().pokec(id, given)
        if id == "all_paths":
            return [[[node["id"] for node in path.nodes]] for (path,) in rows]
        return rows

    def distance(self, source: int, target: int) -> int | None:
        # TuGraph's Cypher has no shortestPath. This is its built-in procedure, which follows
        # relationships both ways unless told otherwise, and looks at most 20 steps far. The manual
        # does not mention "direction". It is read in src/cypher/procedure/procedure.cpp, and
        # without it the answers are wrong.
        [[nodes]] = self.rows(
            "MATCH (a:Person {id: $source}), (b:Person {id: $target}) "
            "CALL algo.shortestPath(a, b, {direction: 'PointingRight', "
            "relationshipQuery: 'KNOWS'}) YIELD nodeCount RETURN nodeCount",
            source=source,
            target=target,
        )
        return nodes - 1 if nodes else None

    def write_many(self, rows: list[dict]) -> None:
        # "UNWIND $rows AS row ... CREATE" creates only one person in TuGraph, and Bolt has no
        # transaction over several statements. So this is one statement with a pattern per person.
        matches, creates, values = [], [], {}
        for i, row in enumerate(rows):
            matches.append(f"(f{i}:Person {{id: $friend{i}}})")
            creates.append(
                f"(:Person {{id: $id{i}, name: $name{i}, age: $age{i}, city: $city{i}}})"
                f"-[:KNOWS {{since: $since{i}}}]->(f{i})"
            )
            values |= {f"{key}{i}": value for key, value in row.items()}
        self.rows(f"MATCH {', '.join(matches)} CREATE {', '.join(creates)}", **values)

    def nearest(self, vector, width):
        found = self.rows(NEAREST + "RETURN p.id", vector=unit(vector), width=width)
        return [id for (id,) in found]

    def nearest_known(self, vector, width):
        [[ids, *known]] = self.rows(NEAREST_KNOWN, vector=unit(vector), width=width)
        return [json.loads(ids), *known]  # TuGraph sends a collected list as text

    def known_nearest(self, id, vector):
        raise Unsupported(
            "Its Cypher has no function for the distance between two vectors, only searches of "
            "a whole vector index, and a query reads a stored vector as text."
        )

    def close(self) -> None:
        self.session.close()


class TuGraph(System):
    name = "TuGraph"
    version = "4.5.2"
    kind = "server"
    platform = "linux/amd64"
    client = "Bolt, neo4j 5.28.2 for Python"
    loader = "lgraph_import, offline"
    defaults = "A commit is confirmed before it is flushed to disk: the durable setting is off."
    sync = "option"
    synced = "The server is started with --durable true."
    width = 200
    vectors = (
        "HNSW with M 16, efConstruction 100 and ef_search 200, the defaults, over vectors "
        "made one long, by L2 distance"
    )
    note = (
        "Shortest paths use the procedure algo.shortestPath, which looks at most 20 steps far. "
        "Its option to follow the direction of relationships is in the source, but not in the "
        "manual. A batch of writes is one long CREATE statement, because UNWIND with CREATE "
        "creates only one node."
    )

    def convert(self, people, knows, folder):
        """The importer reads the files as they are. It needs its configuration next to them."""
        folder.chmod(0o755)
        self.files = folder
        texts = {"import.json": json.dumps(IMPORT)}
        texts |= {"people.csv": people.read_text(), "knows.csv": knows.read_text()}
        for name, text in texts.items():
            (folder / name).write_text(text)
            (folder / name).chmod(0o644)
        return folder / "people.csv", folder / "knows.csv"

    @contextmanager
    def running(self, folder, synced):
        self.durable = synced
        options = ["--platform", self.platform, "-v", f"{self.files}:/files:ro"]
        server = "lgraph_server -d run" + (" --durable true" if synced else "")
        # The importer writes the database before the server opens it.
        waiting = ("bash", "-c", f"until [ -e /tmp/loaded ]; do sleep 0.05; done; exec {server}")
        with container(IMAGE, *options, ports=(7687,), command=waiting) as self.box:
            yield

    def load(self, people, knows):
        docker(
            "exec", self.box, "lgraph_import", "-c", "/files/import.json", "-d", DATA,
            "-u", LOGIN[0], "-p", LOGIN[1],
        )  # fmt: skip
        docker("exec", self.box, "touch", "/tmp/loaded")
        self.address = f"bolt://127.0.0.1:{port_of(self.box, 7687)}"
        self.reconnect()
        wait_until(lambda: self.driver.verify_connectivity() is None, 120)
        session = Session(self.driver)
        config = "CALL dbms.config.list() YIELD name, value WITH name, value "
        [[durable]] = session.rows(config + "WHERE name = 'durable' RETURN value")
        assert durable is self.durable, durable
        session.close()

    def add_vectors(self, vectors):
        """The offline importer refuses vector fields, and SET takes no list, so they are added over
        Bolt with db.upsertVertex."""
        session = self.connect()
        session.rows(
            "CALL db.alterLabelAddFields('vertex', 'Person', "
            "['vector', 'FLOAT_VECTOR', null, true])"
        )
        for rows in rows_of(vectors, 1000):
            rows = [row | {"vector": unit(row["vector"])} for row in rows]
            session.rows("CALL db.upsertVertex('Person', $rows)", rows=rows)
        session.rows("CALL db.addVertexVectorIndex('Person', 'vector', {dimension: 128})")
        session.close()

    def reconnect(self):
        self.driver = GraphDatabase.driver(self.address, auth=LOGIN)

    def prepare_writes(self):
        client = self.connect()
        client.rows("CALL db.createVertexLabel('Guest', 'id', 'id', 'INT64', false)")
        for label in ("VISITS", "CALLS"):
            client.rows(f"""CALL db.createEdgeLabel('{label}', '[["Person", "Person"]]')""")
        client.rows(
            "CALL db.alterLabelAddFields('vertex', 'Person', ['extra', 'INT64', null, true])"
        )
        client.close()

    def connect(self):
        return Session(self.driver)

    def disk(self):
        return size_inside(self.box, DATA)


SYSTEM = TuGraph
