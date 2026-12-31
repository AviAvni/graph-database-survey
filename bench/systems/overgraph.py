# /// script
# requires-python = ">=3.12"
# dependencies = ["overgraph==0.18.2"]
# ///
"""OverGraph, as a library inside the program. A person's id is also the node's key, which is how
OverGraph identifies a node. The library finds a node by its key at once, but a query in GQL reads
all people for that, so there is an index on the id too."""

import csv
import time
from contextlib import contextmanager
from itertools import islice

from overgraph import OverGraph as Database

from bench.system import CYPHER, WHOLE, CypherClient, Retry, System, folder_size, in_parts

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

    def __init__(self, database: Database):
        self.database = database

    def rows(self, query: str, limits: dict | None = None, **parameters) -> list[list]:
        found = self.database.execute_gql(query, parameters, **(limits or {}))
        return [list(row.values()) for row in found["rows"]]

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
        "there is no UNWIND. Shortest paths look at most 16 steps far, the default limit."
    )

    @contextmanager
    def running(self, folder, synced):
        self.folder = folder
        options = {"wal_sync_mode": "immediate"} if synced else {}
        self.database = Database.open(str(folder / "people"), **options)
        mode = self.database.stats().wal_sync_mode
        assert mode == ("immediate" if synced else "group-commit"), mode
        yield
        self.database.close()

    def load(self, people, knows):
        self.database.ingest_mode()
        ids = {}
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
                added = self.database.batch_upsert_nodes(nodes)
                ids.update(zip((row["id"] for row in rows), added, strict=True))
        with knows.open() as source:
            for number, rows in enumerate(batches(csv.DictReader(source))):
                if (
                    number and number % 100 == 0
                ):  # so that the large graph does not pile up in memory
                    self.database.flush()
                self.database.batch_upsert_edges(
                    [
                        {
                            "from_id": ids[row["source"]],
                            "to_id": ids[row["target"]],
                            "label": "KNOWS",
                            "props": {"since": int(row["since"])},
                        }
                        for row in rows
                    ]
                )
        self.database.end_ingest()
        fields = [{"source": "property", "key": "id"}]
        self.database.ensure_node_property_index("Person", {"fields": fields, "kind": "equality"})
        deadline = time.monotonic() + 600
        while (state := self.database.list_node_property_indexes()[0].state) != "ready":
            assert state == "building" and time.monotonic() < deadline, state
            time.sleep(0.01)

    def connect(self):
        return Graph(self.database)

    def disk(self):
        self.database.flush()
        return folder_size(self.folder)


SYSTEM = OverGraph
