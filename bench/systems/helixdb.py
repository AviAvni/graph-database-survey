# /// script
# requires-python = ">=3.12"
# dependencies = ["httpx==0.28.1"]
# ///
"""HelixDB. Release 3.10.1 is the server image v0.0.23."""

import csv
import time
from contextlib import contextmanager
from pathlib import Path

import httpx

from bench.system import (
    COUNT_KNOWS,
    COUNT_PEOPLE,
    CYPHER,
    WHOLE,
    CypherClient,
    Retry,
    System,
    Unsupported,
    container,
    in_parts,
    port_of,
    rows_of,
    size_beside,
)
from probes.common import wait_until

IMAGE = (
    "ghcr.io/helixdb/helixdb:v0.0.23"
    "@sha256:9c1678ad89746689eac5da74927476267737a26345a08313db27c674afe553ac"
)
DATA = "/var/lib/helix"
BATCH = 5000
# The index is only used for a value that UNWIND gives by itself: with {id: row.friend} in the
# pattern, all people are read for every row. So the values are named in a WITH first.
ADD_PEOPLE = (
    "UNWIND $rows AS row "
    "CREATE (:Person {id: row.id, name: row.name, age: row.age, city: row.city})"
)
ADD_KNOWS = (
    "UNWIND $rows AS row WITH row.source AS s, row.target AS t, row.since AS since "
    "MATCH (a:Person {id: s}) MATCH (b:Person {id: t}) CREATE (a)-[:KNOWS {since: since}]->(b)"
)
ADD_ONE = (
    "MATCH (friend:Person {id: $friend}) "
    "CREATE (:Person {id: $id, name: $name, age: $age, city: $city})"
    "-[:KNOWS {since: $since}]->(friend)"
)
ADD_MANY = (
    "UNWIND $rows AS row WITH row.id AS id, row.name AS name, row.age AS age, row.city AS city, "
    "row.since AS since, row.friend AS other "
    "MATCH (friend:Person {id: other}) "
    "CREATE (:Person {id: id, name: name, age: age, city: city})"
    "-[:KNOWS {since: since}]->(friend)"
)


# With both patterns in one MATCH, all relationships are read for every part.
COUNT_KNOWS_OF = (
    "MATCH (a:Person) WHERE a.id >= $low AND a.id < $high "
    "MATCH (a)-[k:KNOWS]->(:Person) RETURN count(k), sum(k.since)"
)
WHOLE_PERSON = ["id", "name", "age", "city"]
# With the last relationship in the same MATCH, all relationships are read.
PATTERN = (
    "MATCH (:Person {id: $id})-[first:KNOWS]->()-[:KNOWS]->()-[third:KNOWS]->(m) "
    "MATCH (m)<-[last:KNOWS]-(n) WHERE last <> first AND last <> third "
    "RETURN n.id, n.name, n.age, n.city LIMIT 1"
)
NO_LABEL = Unsupported("Every node needs a label here, and this node has none.")
ONE_LABEL = Unsupported("A node has exactly one label here, and this needs seven.")
# A search can only be filtered to an index by label and property. Cypher cannot search at all.
INDEXED = {"label": "Person", "property": "vector"}
SET_VECTORS = (
    "UNWIND $rows AS row WITH row.id AS id, row.vector AS vector "
    "MATCH (p:Person {id: id}) SET p.vector = vector"
)


def request(kind: str, returns: list[str], **entries: dict) -> dict:
    """A request of the query API: named operation trees, run in one transaction."""
    queries = [{"query": {"name": name, "root": root}} for name, root in entries.items()]
    return {"request_type": kind, "query": {kind: {"entries": queries, "returns": returns}}}


def equals(property: str, kind: str, value) -> dict:
    return {"eq": {"left": {"property": property}, "right": {"constant": {kind: value}}}}


def person(id: int) -> dict:
    both = [equals("$label", "string", "Person"), equals("id", "i64", id)]
    return {"nodes_where": {"predicate": {"and": {"predicates": both}}}}


def reachable(id: int, steps: int) -> dict:
    """How many other people can be reached, and their ids' sum. Cypher here has no
    variable-length patterns, so this is an operation tree with a repeat."""
    step = {"root": {"out": {"input": "context", "label": "KNOWS"}}}
    config = {"traversal": step, "times": steps, "emit": "after", "max_depth": 100}
    found = {"dedup": {"input": {"repeat": {"input": person(id), "config": config}}}}
    not_self = {"neq": {"left": {"property": "id"}, "right": {"constant": {"i64": id}}}}
    others = {"where": {"input": found, "predicate": not_self}}
    named = {"nodes": {"reference": {"var": "others"}}}
    return request(
        "read",
        ["count", "sum"],
        others=others,
        count={"count": {"input": named}},
        sum={"aggregate_by": {"input": named, "function": "sum", "property": "id"}},
    )


def shortest(source: int, target: int, most: int = 30) -> dict:
    path = {
        "source": {"var": "source"},
        "target": {"var": "target"},
        "label": "KNOWS",
        "direction": "out",
        "max_depth": most,
    }
    return request(
        "read",
        ["path"],
        source=person(source),
        target=person(target),
        path={"shortest_path": path},
    )


def within(id: int, question: str) -> dict:
    """The Pokec questions about everybody within some steps, such as "up_to_2_adults"."""
    step = {"root": {"out": {"input": "context", "label": "KNOWS"}}}
    most = int(question[len("up_to_")])
    config = {"traversal": step, "times": most, "emit": "after", "max_depth": 100}
    found = {"dedup": {"input": {"repeat": {"input": person(id), "config": config}}}}
    if "adults" in question:
        adult = {"gte": {"left": {"property": "age"}, "right": {"constant": {"i64": 18}}}}
        found = {"where": {"input": found, "predicate": adult}}
    wanted = WHOLE_PERSON if "details" in question else ["id"]
    return request("read", ["rows"], rows={"values": {"input": found, "properties": wanted}})


def two_steps(source: int, target: int) -> dict:
    """All shortest paths of at most two steps. The second step is only looked at if there is no
    direct one."""

    def step(nodes: dict) -> dict:
        return {"out": {"input": nodes, "label": "KNOWS"}}

    def paths(last: dict, names: list[str]) -> dict:
        ends = {"where": {"input": last, "predicate": equals("id", "i64", target)}}
        columns = [
            {"property": {"target": {"binding": name}, "source": "id", "alias": name}}
            for name in names
        ]
        end = {"property": {"target": "current", "source": "id", "alias": "last"}}
        return {
            "project_bindings": {"input": ends, "projections": [*columns, end], "distinct": False}
        }

    first = {"bind": {"input": person(source), "name": "first"}}
    middle = {"bind": {"input": step(first), "name": "middle"}}
    body = request(
        "read",
        ["one", "two"],
        one=paths(step(first), ["first"]),
        two=paths(step(middle), ["first", "middle"]),
    )
    body["query"]["read"]["entries"][1]["query"]["condition"] = {"var_empty": "one"}
    return body


def search(input: dict | None, vector: list, k: int) -> dict:
    """The `k` nearest by the index, among all people or among those that `input` gives."""
    query = {"query_vector": {"value": {"f32_array": vector}}, "k": {"literal": k}}
    if input is None:
        return {"vector_search_nodes": INDEXED | query}
    return {"vector_search_nodes_within": INDEXED | query | {"input": input}}


def ten_nearest(vector: list, width: int) -> dict:
    # The API has no setting for one search, so it is asked for `width` people.
    return {"limit": {"input": search(None, vector, width), "count": {"literal": 10}}}


def ids_of(nodes: dict) -> dict:
    return {"values": {"input": nodes, "properties": ["id"]}}


def nearest_then_known(vector: list, width: int) -> dict:
    """The ten, how many people they know, and those people's ids added up, in one request."""
    hits = {"nodes": {"reference": {"var": "hits"}}}
    friends = {"nodes": {"reference": {"var": "friends"}}}
    return request(
        "read",
        ["ids", "count", "sum"],
        hits=ten_nearest(vector, width),
        ids=ids_of(hits),
        friends={"dedup": {"input": {"out": {"input": hits, "label": "KNOWS"}}}},
        count={"count": {"input": friends}},
        sum={"aggregate_by": {"input": friends, "function": "sum", "property": "id"}},
    )


def among_known(id: int, vector: list) -> dict:
    """The ten nearest of the people within two steps. A set this small is compared in full."""
    step = {"root": {"out": {"input": "context", "label": "KNOWS"}}}
    config = {"traversal": step, "times": 2, "emit": "after", "max_depth": 100}
    found = {"dedup": {"input": {"repeat": {"input": person(id), "config": config}}}}
    not_self = {"neq": {"left": {"property": "id"}, "right": {"constant": {"i64": id}}}}
    others = {"where": {"input": found, "predicate": not_self}}
    return request("read", ["ids"], ids=ids_of(search(others, vector, 10)))


class Graph(CypherClient):
    TEXT = CYPHER

    POKEC = {
        "pattern": PATTERN,
        "path_adults": Unsupported(
            "Its shortest path search has no condition on the people along the way."
        ),
        "add_empty": NO_LABEL,
        "add_big": ONE_LABEL,
        "add_100_big": ONE_LABEL,
        "add_pattern": NO_LABEL,
    }

    def __init__(self, url: str):
        self.http = httpx.Client(base_url=url, timeout=1200)

    def post(self, path: str, body: dict) -> dict:
        reply = self.http.post(path, json=body)
        if "query_deadline_exceeded" in reply.text[:200]:
            raise RuntimeError("It stops every query after 30 seconds, and no setting changes that.")
        if reply.status_code == 409 and reply.json().get("retryable"):
            raise Retry(reply.text)
        if reply.status_code != 200:
            raise RuntimeError(f"{reply.status_code} {reply.text[:600]}")
        return reply.json()

    def rows(self, query: str, **parameters) -> list[list]:
        return self.post("/v2/cypher", {"query": query, "parameters": parameters})["rows"]

    def totals(self) -> list[int]:
        [people] = self.rows(COUNT_PEOPLE)
        if people[0] < WHOLE:
            [knows] = self.rows(COUNT_KNOWS)
        else:  # a query may take 30 seconds, and this one takes longer
            knows = in_parts(
                people[0], lambda low, high: self.rows(COUNT_KNOWS_OF, low=low, high=high)[0]
            )
        return [*people, *knows]

    def nearest(self, vector, width):
        body = request("read", ["ids"], ids=ids_of(ten_nearest(vector, width)))
        return [row["id"] for row in self.post("/v2/query", body)["ids"]]

    def nearest_known(self, vector, width):
        found = self.post("/v2/query", nearest_then_known(vector, width))
        total = found["sum"][0]["id_Sum"] if found["sum"] else 0
        return [[row["id"] for row in found["ids"]], found["count"], total]

    def known_nearest(self, id, vector):
        body = among_known(id, vector)
        return [row["id"] for row in self.post("/v2/query", body)["ids"]]

    def create_index(self, spec: dict) -> None:
        """Returns when the index covers what was there before it."""
        create = {"create_index": {"spec": spec, "if_not_exists": True}}
        made = self.post("/v2/query", request("write", ["i"], i=create))["i"]
        status = {"get_index_operation": {"operation_id": made["operation_id"]}}
        deadline = time.monotonic() + 900
        while "succeeded" not in str(self.post("/v2/query", request("read", ["s"], s=status))):
            assert time.monotonic() < deadline, "the index was not built"
            time.sleep(0.05)

    def within(self, id: int, steps: int) -> list[int]:
        found = self.post("/v2/query", reachable(id, steps))
        total = found["sum"][0]["id_Sum"] if found["sum"] else 0
        return [found["count"], total]

    def pokec(self, id, given):
        if id.startswith("up_to_"):
            rows = self.post("/v2/query", within(given["id"], id))["rows"]
            return [[row[name] for name in WHOLE_PERSON if name in row] for row in rows]
        if id == "path":
            # A path has HelixDB's own ids, and only a second request can look up the people's.
            path = self.post("/v2/query", shortest(**given, most=15))["path"]
            if not path:
                return []
            nodes = {"nodes": {"reference": {"ids": path}}}
            pairs = {"value_map": {"input": nodes, "properties": ["$id", "id"]}}
            found = self.post("/v2/query", request("read", ["ids"], ids=pairs))["ids"]
            ids = {row["$id"]: row["id"] for row in found}
            return [[[ids[node] for node in path]]]
        if id == "all_paths":
            found = self.post("/v2/query", two_steps(**given))
            names = ("first", "middle", "last")
            rows = found["one"] or found.get("two") or []
            return [[[row[name] for name in names if name in row]] for row in rows]
        return super().pokec(id, given)

    def distance(self, source: int, target: int) -> int | None:
        """The built-in shortest path gives the nodes of one path."""
        path = self.post("/v2/query", shortest(source, target))["path"]
        return len(path) - 1 if path else None

    def write_one(self, row: dict) -> None:
        self.rows(ADD_ONE, **row)

    def write_many(self, rows: list[dict]) -> None:
        self.rows(ADD_MANY, rows=rows)

    def close(self) -> None:
        self.http.close()


def read(path: Path, texts: tuple[str, ...] = ()):
    with path.open(encoding="utf-8", newline="") as file:
        for row in csv.DictReader(file):
            yield {k: v if k in texts else int(v) for k, v in row.items()}


def batches(rows):
    batch = []
    for row in rows:
        batch.append(row)
        if len(batch) == BATCH:
            yield batch
            batch = []
    if batch:
        yield batch


class HelixDB(System):
    name = "HelixDB"
    version = "3.10.1"
    kind = "server"
    client = "HTTP API, httpx 0.28.1"
    loader = "Cypher UNWIND in batches of 5,000 over HTTP, with an equality index on the id"
    defaults = "Data is kept in memory only, so every write is lost when the server stops."
    sync = "option"
    synced = "HELIX_DATA_DIR, which keeps the data in a local folder and syncs every write"
    note = (
        "A write is confirmed at the next upload of its log, every 100 ms by default, in memory "
        "too. Without HELIX_DATA_DIR nothing is on disk. Traversals and shortest paths, of at most "
        "30 steps, use its query API, because its Cypher has no patterns of variable length. "
        "Vector searches use the query API too. Among the people within two steps, up to 8,192 "
        "are all compared, as documented; larger sets would be searched approximately."
    )
    width = 10
    vectors = (
        "HNSW with M 16, efConstruction 200 and a search beam of 100 or the number of people "
        "asked for, if that is more, the defaults"
    )

    @contextmanager
    def running(self, folder, synced):
        options = ["-e", "DO_NOT_TRACK=1", "-e", "HELIX_TELEMETRY_LEVEL=off", "-v", DATA]
        if synced:
            options += ["-e", f"HELIX_DATA_DIR={DATA}"]
        with container(IMAGE, *options, ports=(8080,)) as self.box:
            self.url = f"http://127.0.0.1:{port_of(self.box, 8080)}"
            wait_until(lambda: httpx.get(f"{self.url}/readyz").status_code == 200, 90)
            checks = httpx.get(f"{self.url}/v2/diagnostics").json()["checks"]
            [durability] = [c for c in checks if c["id"] == "storage.durability"]
            assert ("in memory" in durability["summary"]) != synced, durability
            yield

    def load(self, people, knows):
        client = Graph(self.url)
        client.create_index(
            {"node_equality": {"label": "Person", "property": "id", "unique": False}}
        )
        for rows in batches(read(people, ("name", "city"))):
            client.rows(ADD_PEOPLE, rows=rows)
        for rows in batches(read(knows)):
            client.rows(ADD_KNOWS, rows=rows)
        client.close()

    def add_vectors(self, vectors):
        # The vectors first, so that the whole index is built at once. Later writes would wait in
        # a queue, which a search compares one by one.
        client = Graph(self.url)
        for rows in rows_of(vectors, 1000):
            client.rows(SET_VECTORS, rows=rows)
        client.create_index({"node_vector": INDEXED | {"dimension": 128, "metric": "cosine"}})
        client.close()

    def connect(self):
        return Graph(self.url)

    def disk(self):
        return size_beside(self.box, DATA)


SYSTEM = HelixDB
