# /// script
# requires-python = ">=3.12"
# dependencies = ["overgraph==0.18.2"]
# ///
"""OverGraph, as a library inside the program. A person's id is also the node's key, which is how
OverGraph identifies a node. The library finds a node by its key at once, but a query in GQL reads
all people for that, so there is an index on the id too."""

import csv
import itertools
import os
import time
from contextlib import contextmanager
from itertools import islice

from overgraph import OverGraph as Database
from overgraph import OverGraphError

from bench.pokec import CYPHER as POKEC
from bench.pokec import LONG, PROOFS, each_once
from bench.system import (
    CYPHER,
    WHOLE,
    CypherClient,
    Retry,
    System,
    Unsupported,
    folder_size,
    in_parts,
)

BATCH = 10_000
# A query stops with an error when it passes one of these limits, 65,536 or 4,096 by default.
# Memory for all of it is reserved at once, 32 bytes each, so a limit of a billion fails.
LIMITS = dict.fromkeys(
    (
        "max_frontier",
        "max_paths_per_start",
        "max_intermediate_bindings",
        "max_pipeline_rows",
    ),
    10_000_000,
)
# An answer has at most 10,000 rows by default, and a query that names no label is refused.
POKEC_LIMITS = LIMITS | {"max_rows": 100_000, "allow_full_scan": True}
# Enough for a query that reads every person once. Higher limits would only reserve memory.
EVERYBODY = dict.fromkeys(LIMITS, 1_000_000) | {
    "max_rows": 100_000,
    "max_order_materialization": 1_000_000,
    "allow_full_scan": True,
}
NEW_KEYS = itertools.count(1)

# The people whom a search found, by the ids that OverGraph itself gave them.
KNOWN_OF = (
    "MATCH (p:Person) WHERE id(p) IN $found "
    # A path of one step is followed from p. Without that, every relationship is read.
    "OPTIONAL MATCH (p)-[:KNOWS*1..1]->(f:Person) "
    "RETURN collect(DISTINCT p.id), count(DISTINCT f.id), sum(DISTINCT f.id)"
)


def limits_for(query: str) -> dict:
    """With relationships or without."""
    return POKEC_LIMITS if "[" in query else EVERYBODY


def steps(most: int) -> str:
    # With the start in a MATCH of its own, the path is followed from that end.
    return (
        "MATCH (a:Person {id: $id}) WITH a "
        f"MATCH (a)-[:KNOWS*1..{most}]->(b:Person) WHERE b.id <> $id "
        "WITH DISTINCT b RETURN count(b), sum(b.id)"
    )


COUNT_KNOWS = "MATCH (:Person)-[k:KNOWS]->(:Person) RETURN count(k), sum(k.since)"
COUNT_KNOWS_OF = (
    "MATCH (a:Person)-[k:KNOWS]->(:Person) WHERE a.id >= $low AND a.id < $high "
    "RETURN count(k), sum(k.since)"
)


def batches(rows):
    rows = iter(rows)
    while batch := list(islice(rows, BATCH)):
        yield batch


def patiently(write, batch):
    """A write that has waited a second for memory to be flushed is refused, and may be retried."""
    while True:
        try:
            return write(batch)
        except Exception as error:
            if "retryable: true" not in str(error):
                raise
            time.sleep(0.1)


def from_start(query: str) -> str:
    return query.replace("MATCH (:Person {id: $id})", "MATCH (a:Person {id: $id}) WITH a MATCH (a)")


# Both ends of a shortest path have to be found before it.
BOTH = "MATCH (a:Person {id: $source}) WITH a MATCH (b:Person {id: $target}) WITH a, b "
NO_LABEL = Unsupported("Every node needs a label here, and this node has none.")
BIG = {
    "p1": True,
    "p2": 42,
    "p3": "A text that is somewhat longer than the other one",
    "p4": "A short text",
    "p5": 234.434,
    "p6": 11.11,
    "p7": False,
}
SEVEN = [f"L{number}" for number in range(1, 8)]


def new_key() -> str:
    """Every node needs a key. One that exists would change that node instead of adding one."""
    return f"{os.getpid()}-{next(NEW_KEYS)}"


class Graph(CypherClient):
    TEXT = {
        "lookup": "MATCH (p:Person {id: $id}) RETURN p.name, p.age, p.city",
        "steps_1": steps(1),
        "steps_2": steps(2),
        "steps_3": steps(3),
        "shortest_path": "MATCH (a:Person {id: $source}) WITH a "
        "MATCH (b:Person {id: $target}) WITH a, b "
        "MATCH p = shortestPath((a)-[:KNOWS*1..16]->(b)) RETURN length(p)",
        "aggregate": CYPHER["aggregate"],
        "write_single": "MATCH (friend:Person {id: $friend}) "
        "CREATE (:Person {elementKey: $new, id: $id, name: $name, age: $age, city: $city})"
        "-[:KNOWS {since: $since}]->(friend)",
    }

    POKEC = {
        id: from_start(query)
        for id, query in POKEC.items()
        if id.startswith(("exact_", "up_to_", "any_friend"))
    } | {
        # A path may use a relationship twice here, unless the query forbids it.
        **{id: from_start(each_once(id)) for id in LONG},
        "path": BOTH + "MATCH p = shortestPath((a)-[:KNOWS*1..15]->(b)) RETURN nodeIds(p)",
        "path_adults": Unsupported(
            "A search for a shortest path takes no condition on the people on the way."
        ),
        "all_paths": BOTH + "MATCH p = allShortestPaths((a)-[:KNOWS*1..2]->(b)) RETURN nodeIds(p)",
        "add_person": "CREATE (n:Guest {elementKey: $key, id: $id}) RETURN n.id",
        "add_big": POKEC["add_big"].replace("{", "{elementKey: $key, "),
        "add_empty": NO_LABEL,
        "add_pattern": NO_LABEL,
        "add_friend": BOTH + "CREATE (a)-[e:VISITS]->(b) RETURN a.id, type(e), b.id",
        "add_friend_only": BOTH + "CREATE (a)-[:CALLS]->(b)",
    }

    def __init__(self, database: Database):
        self.database = database

    def pokec(self, id, given):
        if id == "add_100_big":
            return self.add_100_big()
        query = self.POKEC.get(id, POKEC[id])
        if isinstance(query, Unsupported):
            raise query
        if id == "add_person":
            given = given | {"key": str(given["id"])}
        elif id == "add_big":
            given = {"key": new_key()}
        try:
            rows = self.rows(query, limits_for(query), **given)
        except OverGraphError as error:
            if "max_frontier exceeded" not in str(error):
                raise
            # With a limit of 25 million it ran out of memory on the same question.
            raise RuntimeError(
                "It stopped at our limit on paths, and a higher one needs more than 4 GB of memory."
            ) from error
        if id in ("path", "all_paths"):  # OverGraph's own ids
            return [[self.people(path)] for [path] in rows]
        return rows

    def pokec_proof(self, id):
        if isinstance(query := self.POKEC.get(id), Unsupported):
            raise query
        return self.rows(PROOFS[id], limits_for(PROOFS[id]))[0]

    def rows(self, query: str, limits: dict | None = None, **parameters) -> list[list]:
        found = self.database.execute_gql(query, parameters, **(limits or {}))
        return [list(row.values()) for row in found["rows"]]

    def search(self, vector: list, k: int, ef_search: int | None, **scope) -> list[int]:
        """OverGraph's own ids, nearest first. GQL has no vector search, so this is a method."""
        hits = self.database.vector_search(
            "dense", k, dense_query=vector, ef_search=ef_search, **scope
        )
        return [hit.node_id for hit in hits]

    def people(self, found: list[int]) -> list[int]:
        return [int(node.key) for node in self.database.get_nodes(found)]

    def nearest(self, vector, width):
        return self.people(self.search(vector, 10, width))

    def nearest_known(self, vector, width):
        found = self.search(vector, 10, width)
        return self.rows(KNOWN_OF, LIMITS, found=found)[0]

    def known_nearest(self, id, vector):
        start = self.database.get_node_by_key("Person", str(id)).id
        found = self.search(
            vector,
            11,  # the start is part of the neighbourhood, and is left out below
            None,
            scope_start_node_id=start,
            scope_max_depth=2,
            scope_direction="outgoing",
            scope_edge_label_filter=["KNOWS"],
        )
        return self.people([node for node in found if node != start][:10])

    def totals(self):
        [people] = self.rows("MATCH (p:Person) RETURN count(p), sum(p.age)", LIMITS)
        if people[0] < WHOLE:
            [knows] = self.rows(COUNT_KNOWS, LIMITS)
        else:  # all at once needs more than 4 GB
            knows = in_parts(
                people[0],
                lambda low, high: self.rows(COUNT_KNOWS_OF, LIMITS, low=low, high=high)[0],
            )
        return [*people, *knows]

    def lookup(self, id):
        [row] = self.rows(self.TEXT["lookup"], id=id)
        return row

    def within(self, id, steps):
        [[count, total]] = self.rows(self.TEXT[f"steps_{steps}"], LIMITS, id=id)
        return [count, total or 0]

    def distance(self, source, target):
        found = self.rows(self.TEXT["shortest_path"], source=source, target=target)
        return found[0][0] if found else None

    def add_100_big(self) -> list:
        # GQL here has no UNWIND, so this is a write transaction of the library.
        transaction = self.database.begin_write_txn()
        transaction.stage(
            [
                {"op": "upsert_node", "labels": SEVEN, "key": new_key(), "props": BIG}
                for _ in range(100)
            ]
        )
        transaction.commit()
        return []

    def write_one(self, row):
        try:
            self.rows(
                self.TEXT["write_single"],
                new=str(row["id"]),
                **{name: row[name] for name in ("id", "name", "age", "city", "since", "friend")},
            )
        except Exception as error:
            # It has room for eight waiting writes, and refuses another one before it starts.
            if "conflict" in str(error).lower() or "retryable: true" in str(error):
                raise Retry from error
            raise

    def write_many(self, rows):
        # GQL here has no UNWIND, so this is a write transaction of the library.
        operations = []
        for row in rows:
            key = str(row["id"])
            operations.append(
                {
                    "op": "upsert_node",
                    "alias": key,
                    "labels": ["Person"],
                    "key": key,
                    "props": {name: row[name] for name in ("id", "name", "age", "city")},
                }
            )
            operations.append(
                {
                    "op": "upsert_edge",
                    "from": {"local": key},
                    "to": {"labels": "Person", "key": str(row["friend"])},
                    "label": "KNOWS",
                    "props": {"since": row["since"]},
                }
            )
        transaction = self.database.begin_write_txn()
        transaction.stage(operations)
        transaction.commit()


class OverGraph(System):
    name = "OverGraph"
    version = "0.18.2"
    kind = "embedded"
    platform = "linux/amd64"
    client = "Python library, overgraph 0.18.2, queries in GQL"
    loader = (
        "batch_upsert_nodes and batch_upsert_edges in ingest mode, 10,000 at a time, and "
        "then an equality index on the id"
    )
    defaults = (
        "Commits are synced to disk in groups, every 50 ms, so a crash can lose the latest ones."
    )
    sync = "option"
    synced = 'wal_sync_mode="immediate"'
    note = (
        "Traversals and the totals raise the query limits on paths and rows, which are passed "
        "with each request. A batch of writes uses a write transaction of the library, because "
        "there is no UNWIND. Shortest paths look at most 16 steps far, the default limit. "
        "GQL has no vector search, so the search is a method of the library, which gives "
        "OverGraph's own ids. Looking up the people and whom they know is a second call."
    )
    width = 128
    vectors = "HNSW in each segment with m 16, ef_construction 200 and ef_search 128, the defaults"

    with_vectors = None  # the vectors, if there are any

    def convert_vectors(self, vectors, folder):
        """A node is written whole, so the vectors are loaded with the people."""
        self.with_vectors = vectors

    @contextmanager
    def running(self, folder, synced):
        self.folder = folder
        options = {"wal_sync_mode": "immediate"} if synced else {}
        if self.with_vectors:  # only possible when the database is created
            options |= {"dense_vector_dimension": 128, "dense_vector_metric": "cosine"}
        self.database = Database.open(str(folder / "people"), **options)
        mode = self.database.stats().wal_sync_mode
        assert mode == ("immediate" if synced else "group-commit"), mode
        yield
        self.database.close()

    def load(self, people, knows):
        self.database.ingest_mode()
        ids = {}
        vectors = self.with_vectors.open() if self.with_vectors else None
        with people.open() as source:
            for rows in batches(csv.DictReader(source)):
                nodes = [
                    {
                        "labels": ["Person"],
                        "key": row["id"],
                        "props": row | {"id": int(row["id"]), "age": int(row["age"])},
                    }
                    for row in rows
                ]
                if vectors:
                    for node, line in zip(nodes, vectors, strict=False):
                        node["dense_vector"] = [float(part) for part in line.split(",")]
                added = patiently(self.database.batch_upsert_nodes, nodes)
                ids.update(zip((row["id"] for row in rows), added, strict=True))
        with knows.open() as source:
            for rows in batches(csv.DictReader(source)):
                patiently(
                    self.database.batch_upsert_edges,
                    [
                        {
                            "from_id": ids[row["source"]],
                            "to_id": ids[row["target"]],
                            "label": "KNOWS",
                            "props": {"since": int(row["since"])},
                        }
                        for row in rows
                    ],
                )
        self.database.end_ingest()
        fields = [{"source": "property", "key": "id"}]
        self.database.ensure_node_property_index("Person", {"fields": fields, "kind": "equality"})
        deadline = time.monotonic() + 600
        while (state := self.database.list_node_property_indexes()[0].state) != "ready":
            assert state == "building" and time.monotonic() < deadline, state
            time.sleep(0.01)

    def add_vectors(self, vectors):  # they were loaded with the people
        # Vectors that are still in memory are compared one by one. A flush builds their index.
        self.database.flush()

    def connect(self):
        return Graph(self.database)

    def disk(self):
        self.database.flush()
        return folder_size(self.folder)


SYSTEM = OverGraph
