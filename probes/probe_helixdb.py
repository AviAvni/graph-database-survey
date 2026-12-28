# /// script
# requires-python = ">=3.12"
# ///
"""Confirms HelixDB features by running them. Needs Docker: uv run probes/probe_helixdb.py
Release 3.10.1 of HelixDB is CLI 3.10.1 and the server image v0.0.23, built from the same commit."""

import json
import platform
import socket
import ssl
import subprocess
import time
import urllib.error
import urllib.request
from contextlib import contextmanager

from common import container, download, main, probe, refused, wait_until

VERSION = "3.10.1"
IMAGE = (
    "ghcr.io/helixdb/helixdb:v0.0.23"
    "@sha256:9c1678ad89746689eac5da74927476267737a26345a08313db27c674afe553ac"
)
# Only runs the released command line, which is a Linux program.
LINUX = "python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f"
CLI = f"https://github.com/HelixDB/helix-db/releases/download/v{VERSION}/helix-"
CLI_BUILDS = {
    "x86_64": ("x86_64", "65a38e3b132dd400b2520cf64b1cbcf01bb2e9583502bf7785de3b49f151f096"),
    "aarch64": ("aarch64", "a5ecffc9984d92c7db70ddc0f535f1231d3edfa9608d0afff6f7ab465c102afa"),
}
QUIET = ["-e", "DO_NOT_TRACK=1", "-e", "HELIX_TELEMETRY_LEVEL=off"]
node: str
address: str


def published(name: str) -> str:
    listing = ["docker", "port", name, "8080"]
    return subprocess.run(listing, check=True, capture_output=True, text=True).stdout.split()[0]


def ready(at: str) -> None:
    wait_until(lambda: urllib.request.urlopen(f"http://{at}/readyz", timeout=2).status == 200, 60)


@contextmanager
def helixdb(*options: str):
    with container(IMAGE, 8080, *QUIET, *options) as (name, port):
        ready(f"127.0.0.1:{port}")
        yield name, f"127.0.0.1:{port}"


def restart(name: str) -> str:
    subprocess.run(["docker", "restart", "-t", "5", name], check=True, capture_output=True)
    at = published(name)
    ready(at)
    return at


def post(path: str, body: dict, at: str | None = None, **headers: str) -> dict:
    headers["Content-Type"] = "application/json"
    url = f"http://{at or address}{path}"
    request = urllib.request.Request(url, json.dumps(body).encode(), headers)
    try:
        return json.load(urllib.request.urlopen(request, timeout=20))
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"{error.code} {error.read().decode()}") from None


def cypher(query: str, at: str | None = None, **headers: str) -> list[list]:
    return post("/v2/cypher", {"query": query}, at, **headers)["rows"]


def batch(kind: str, **entries: dict) -> dict:
    """An operation-tree request: the named entries run in one transaction."""
    queries = [{"query": {"name": name, "root": root}} for name, root in entries.items()]
    query = {kind: {"entries": queries, "returns": list(entries)}}
    return post("/v2/query", {"request_type": kind, "query": query})


def add(label: str, **properties: dict) -> dict:
    values = [[name, {"value": value}] for name, value in properties.items()]
    return {"add_n": {"label": label, "properties": values}}


def equals(source: dict | None, name: str, value: str) -> dict:
    test = {"eq": {"left": {"property": name}, "right": {"constant": {"string": value}}}}
    if source is None:
        return {"nodes_where": {"predicate": test}}
    return {"where": {"input": source, "predicate": test}}


def labelled(label: str) -> dict:
    return equals(None, "$label", label)


def values(source: dict, *properties: str) -> dict:
    return {"value_map": {"input": source, "properties": list(properties)}}


def create_index(spec: dict) -> None:
    created = batch("write", i={"create_index": {"spec": spec, "if_not_exists": True}})
    status = {"get_index_operation": {"operation_id": created["i"]["operation_id"]}}
    wait_until(lambda: "succeeded" in json.dumps(batch("read", s=status)), 60)


@probe
def property_graph():
    cypher("CREATE (:P {x: 1})-[:OWNS {y: 2}]->(:Q {z: 3})")
    assert cypher("MATCH (a:P)-[r:OWNS]->(b:Q) RETURN a.x, r.y, b.z") == [[1, 2, 3]]
    refused(lambda: cypher("CREATE (:P:Q)"), "multiple_node_labels")


@probe
def typed_schema():
    # Nodes of one label need not agree on a property's type, or have it.
    for properties in ("{x: 1}", "{x: 'one'}", "{}"):
        cypher(f"CREATE (:Loose {properties})")
    assert len(cypher("MATCH (n:Loose) RETURN n.x")) == 3
    declare = "CREATE CONSTRAINT FOR (n:Loose) REQUIRE n.x IS :: INTEGER"
    refused(lambda: cypher(declare), "syntax_error")


@probe
def constraints():
    create_index({"node_equality": {"label": "U", "property": "email", "unique": True}})
    cypher("CREATE (:U {email: 'a'})")
    refused(lambda: cypher("CREATE (:U {email: 'a'})"), "unique_constraint_violation")
    required = "CREATE CONSTRAINT FOR (n:U) REQUIRE n.name IS NOT NULL"
    refused(lambda: cypher(required), "syntax_error")


@probe
def nested_values():
    inner = {"array": [{"array": [{"i64": 1}]}]}
    batch("write", n=add("Nest", m={"object": {"a": {"i64": 1}, "l": inner}}))
    assert cypher("MATCH (n:Nest) RETURN n.m") == [[{"a": 1, "l": [[1]]}]]
    refused(lambda: cypher("CREATE (:Nest {m: {a: 1}})"), "scalar lists")


@probe
def temporal_spatial():
    cypher("CREATE (:When {at: datetime('2026-12-27T12:00:00+02:00')})")
    query = "MATCH (n:When) WHERE n.at > datetime('2026-01-01') RETURN n.at, n.at.hour"
    assert cypher(query) == [["2026-12-27T10:00:00.000Z", 10]]
    point = "CREATE (:When {p: point({latitude: 32, longitude: 34})})"
    refused(lambda: cypher(point), "does not support function `point`")


@probe
def opencypher():
    cypher("CREATE (:C {id: 1})-[:NEXT]->(:C {id: 2})")
    cypher("MATCH (n:C {id: 1}) SET n.name = 'first'")
    query = "MATCH (n:C) OPTIONAL MATCH (n)-[:NEXT]->(m) RETURN n.id AS id, count(m) ORDER BY id"
    assert cypher(query) == [[1, 1], [2, 0]]
    refused(lambda: cypher("MERGE (n:C {id: 3})"), "does not support MERGE")
    refused(lambda: cypher("RETURN 1 AS x UNION RETURN 2 AS x"), "does not support UNION")


@probe
def variable_length_paths():
    cypher("CREATE (:V {k: 'a'})-[:HOP]->(:V {k: 'b'})-[:HOP]->(:V {k: 'c'})-[:HOP]->(:V {k: 'd'})")
    config = {
        "traversal": {"root": {"out": {"input": "context", "label": "HOP"}}},
        "times": 2,
        "emit": "after",
        "max_depth": 100,
    }
    repeat = {"repeat": {"input": equals(labelled("V"), "k", "a"), "config": config}}
    found = batch("read", r=values(repeat, "k"))["r"]
    assert sorted(row["k"] for row in found) == ["b", "c"], found
    star = "MATCH (a:V)-[:HOP*1..2]->(b) RETURN b.k"
    refused(lambda: cypher(star), "does not support variable-length")


@probe
def shortest_paths():
    # The direct road costs 10 and the detour 2.
    cypher("CREATE (:S {k: 'a'})-[:ROAD {km: 10}]->(:S {k: 'd'})")
    detour = "CREATE (a)-[:ROAD {km: 1}]->(:S {k: 'b'})-[:ROAD {km: 1}]->(d)"
    cypher(f"MATCH (a:S {{k: 'a'}}), (d:S {{k: 'd'}}) {detour}")
    path = {
        "source": {"var": "a"},
        "target": {"var": "d"},
        "label": "ROAD",
        "direction": "out",
        "max_depth": 6,
    }
    a, d = equals(labelled("S"), "k", "a"), equals(labelled("S"), "k", "d")
    found = batch("read", a=a, d=d, p={"shortest_path": path})
    assert found["p"] == [found["a"][0]["$id"], found["d"][0]["$id"]], found
    query = "MATCH p = shortestPath((:S {k: 'a'})-[:ROAD]->(:S {k: 'd'})) RETURN p"
    refused(lambda: cypher(query), "does not support shortest paths")


def document(title: str, embedding: list[float]) -> dict:
    return add(
        "Doc",
        title={"string": title},
        body={"string": f"a ripe {title}"},
        embedding={"f32_array": embedding},
    )


NEAREST = {
    "label": "Doc",
    "property": "embedding",
    "query_vector": {"value": {"f32_array": [0.1, 1.0]}},
    "k": {"literal": 1},
}


def titles(source: dict) -> list[str]:
    return [row["title"] for row in batch("read", r=values(source, "title"))["r"]]


@probe
def vector_index():
    create_index(
        {
            "node_vector": {
                "label": "Doc",
                "property": "embedding",
                "dimension": 2,
                "metric": "cosine",
            }
        }
    )
    batch("write", x=document("apple", [1.0, 0.0]), y=document("banana", [0.0, 1.0]))
    assert titles({"vector_search_nodes": NEAREST}) == ["banana"]


@probe
def full_text_index():
    create_index({"node_text": {"label": "Doc", "property": "body"}})
    search = {
        "label": "Doc",
        "property": "body",
        "query_text": {"value": {"string": "APPLE"}},
        "k": {"literal": 5},
    }
    query = values({"text_search_nodes": search}, "title", "$score")
    [hit] = batch("read", r=query)["r"]
    assert hit["title"] == "apple" and hit["$score"] > 0, hit


@probe
def graph_vector_queries():
    cypher("MATCH (d:Doc {title: 'apple'}) CREATE (:Owner)-[:HOLDS]->(d)")
    reached = {"out": {"input": labelled("Owner"), "label": "HOLDS"}}
    # Banana is nearer, but the traversal does not reach it.
    assert titles({"vector_search_nodes_within": {"input": reached, **NEAREST}}) == ["apple"]


def plan(query: str) -> str:
    return json.dumps(post("/v2/cypher/explain", {"query": query}))


@probe
def property_indexes():
    query = "MATCH (n:I {code: 'c'}) RETURN n"
    assert "node_eq:I:code" not in plan(query)
    create_index({"node_equality": {"label": "I", "property": "code", "unique": False}})
    assert "node_eq:I:code" in plan(query), plan(query)


@probe
def query_plans():
    assert "label_scan" in plan("MATCH (n:Planned) RETURN n")
    assert '"effect": "Write"' in plan("CREATE (:Planned)")
    assert cypher("MATCH (n:Planned) RETURN count(n)") == [[0]]


@probe
def acid():
    create_index({"node_equality": {"label": "Key", "property": "k", "unique": True}})
    batch("write", a=add("Key", k={"string": "taken"}))
    both = {"a": add("Undone", x={"i64": 1}), "b": add("Key", k={"string": "taken"})}
    refused(lambda: batch("write", **both), "unique_constraint_violation")
    assert cypher("MATCH (n:Undone) RETURN n.x") == []
    batch("write", a=add("Done", x={"i64": 1}), b=add("Done", x={"i64": 2}))
    assert cypher("MATCH (n:Done) RETURN n.x AS x ORDER BY x") == [[1], [2]]


@probe
def durability_settings():
    with helixdb("-e", "HELIX_WAL_FLUSH_INTERVAL_MS=1000") as (_, at):

        def seconds(**headers: str) -> float:
            start = time.monotonic()
            for _ in range(3):
                cypher("CREATE (:D)", at, **headers)
            return time.monotonic() - start

        waiting, skipping = seconds(), seconds(**{"X-Helix-Await-Durable": "false"})
        assert waiting > 1.5 and skipping < waiting / 3, (waiting, skipping)


@probe
def in_memory():
    with helixdb() as (name, at):
        cypher("CREATE (:M {id: 1})", at)
        assert cypher("MATCH (n:M) RETURN n.id", at) == [[1]]
        assert cypher("MATCH (n:M) RETURN n.id", restart(name)) == []


@probe
def on_disk():
    options = ("-e", "HELIX_DATA_DIR=/var/lib/helix", "-v", "/var/lib/helix")
    with helixdb(*options) as (name, at):
        cypher("CREATE (:K {id: 1})", at)
        assert cypher("MATCH (n:K) RETURN n.id", restart(name)) == [[1]]


@probe
def server():
    assert cypher("RETURN 42 AS n") == [[42]]


@probe
def container_image():
    query = ["docker", "inspect", "-f", "{{.Config.Image}} {{.State.Running}}", node]
    found = subprocess.run(query, check=True, capture_output=True, text=True).stdout
    assert found.split() == [IMAGE, "true"], found


@probe
def http_api():
    health = urllib.request.urlopen(f"http://{address}/healthz", timeout=5)
    assert health.status == 200
    assert batch("write", n=add("H"))["n"]
    assert cypher("MATCH (n:H) RETURN count(n)") == [[1]]


@probe
def bolt():
    host, port = address.split(":")
    with socket.create_connection((host, int(port)), timeout=5) as connection:
        # A Bolt handshake, offering version 5.
        connection.sendall(bytes.fromhex("6060b01700000005" + "00" * 12))
        answer = connection.recv(100)
    assert answer.startswith(b"HTTP/1.1 400"), answer


@probe
def command_line():
    arch, sha256 = CLI_BUILDS[{"arm64": "aarch64"}.get(platform.machine(), platform.machine())]
    program = download(f"{CLI}{arch}-unknown-linux-gnu", sha256)
    (program.parent / "helix.toml").write_text('[project]\nname = "probe"\n\n[local.dev]\n')
    run = ["docker", "run", "--rm", "--network", f"container:{node}", *QUIET]
    run += ["-e", "HELIX_NO_UPDATE_CHECK=1", "-v", f"{program.parent}:/project:ro"]
    run += ["-w", "/project", LINUX, f"./{program.name}", "cypher", "--port", "8080", "-e"]
    done = subprocess.run([*run, "RETURN 42 AS n"], check=True, capture_output=True, text=True)
    assert json.loads(done.stdout) == {"columns": ["n"], "rows": [[42]]}, done.stdout


@probe
def authentication():
    # No credentials and made-up ones are both accepted, for writes too.
    assert cypher("CREATE (n:Anyone) RETURN 1 AS n") == [[1]]
    assert cypher("RETURN 1 AS n", Authorization="Bearer wrong") == [[1]]


@probe
def role_based_access():
    refused(lambda: cypher("CREATE USER reader SET PASSWORD 'secret'"), "syntax_error")
    refused(lambda: cypher("GRANT ROLE reader TO someone"), "syntax_error")


@probe
def encryption_in_transit():
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    url = f"https://{address}/healthz"
    refused(lambda: urllib.request.urlopen(url, timeout=5, context=context), "ssl")


@probe
def bulk_import():
    load = "LOAD CSV FROM 'file:///data.csv' AS row RETURN row"
    refused(lambda: cypher(load), "does not support LOAD")


if __name__ == "__main__":
    with helixdb() as (node, address):
        main("HelixDB", VERSION)
