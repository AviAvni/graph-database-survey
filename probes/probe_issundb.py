# /// script
# requires-python = ">=3.12"
# dependencies = ["issundb==0.1.0a31"]
# ///
"""Confirms IssunDB features by running them. Needs Docker for the server and command
line, and Linux for the Python package: uv run probes/probe_issundb.py"""

import importlib.metadata
import itertools
import json
import subprocess
import sys
import tempfile
import threading
import urllib.request
from pathlib import Path

from common import container, main, probe, refused, wait_until
from issundb import IssunDB

VERSION = "0.1.0-alpha.31"
IMAGE = (
    f"ghcr.io/issundb/issundb:v{VERSION}"
    "@sha256:e86b0fa234eb44ae024b3353128f3aa30dd6311f54abcb459b4f56347e550c8b"
)
# The published image is built for amd64 only.
PLATFORM = ("--platform", "linux/amd64")
names = (f"probe{i}" for i in itertools.count())
folder: Path
BASE: str


def new_path() -> str:
    return str(folder / next(names))


def rows(on: IssunDB, query: str) -> list[list]:
    return [record["values"] for record in json.loads(on.query(query))["records"]]


def graph(*setup: str) -> IssunDB:
    """A new database after running the setup queries."""
    new = IssunDB(new_path())
    for query in setup:
        new.query(query)
    return new


def elsewhere(code: str, path: str) -> None:
    """Runs Python in another process, with `db` open on `path`."""
    start = f"from issundb import IssunDB; db = IssunDB({path!r}); "
    subprocess.run([sys.executable, "-c", start + code], check=True, capture_output=True)


def post(url: str, body: dict, headers: dict | None = None):
    headers = {"Content-Type": "application/json", **(headers or {})}
    request = urllib.request.Request(url, json.dumps(body).encode(), headers)
    return urllib.request.urlopen(request, timeout=20)


def query(text: str) -> list[list]:
    return json.load(post(f"{BASE}/v1/query", {"query": text}))["records"]


@probe
def property_graph():
    g = graph("CREATE (:A {x: 1})-[:R {y: 2}]->(:B)")
    assert rows(g, "MATCH (a:A)-[r:R]->(:B) RETURN a.x, r.y") == [[1, 2]]


@probe
def constraints():
    g = graph(
        "CREATE CONSTRAINT ON (p:P) ASSERT p.id IS UNIQUE",
        "CREATE CONSTRAINT ON (q:Q) ASSERT EXISTS(q.id)",
        "CREATE (:P {id: 1})",
    )
    refused(lambda: g.query("CREATE (:P {id: 1})"), "unique constraint violation")
    refused(lambda: g.query("CREATE (:Q {x: 1})"), "required constraint violation")


@probe
def nested_values():
    g = graph("CREATE (:A {list: [1, [2, 3]], map: {x: [4]}})")
    assert rows(g, "MATCH (a:A) RETURN a.list, a.map") == [[[1, [2, 3]], {"x": [4]}]]
    refused(lambda: g.query("MATCH (a:A) SET a.z = [{k: 1}]"), "list containing a map")


@probe
def temporal_spatial():
    g = graph("CREATE (:A {d: date('2026-12-27')})")
    query = "MATCH (a:A) RETURN a.d.year, a.d < date('2027-01-01')"
    assert rows(g, query) == [[2026, True]]
    missing = "RETURN point({latitude: 32, longitude: 34})"
    refused(lambda: g.query(missing), "unknown function: point")


@probe
def opencypher():
    g = graph("UNWIND range(1, 4) AS i MERGE (:N {id: i})", "MATCH (n:N {id: 4}) DELETE n")
    query = "MATCH (n:N) WITH n ORDER BY n.id DESC RETURN collect(n.id), sum(n.id)"
    assert rows(g, query) == [[[3, 2, 1], 6]]
    path = "MATCH p = shortestPath((a)-[*]->(b)) RETURN p"
    refused(lambda: g.query(path), "unexpected identifier `shortestpath`")
    refused(lambda: g.query("MATCH (n) RETURN n{.id}"), "unexpected `{`")
    refused(lambda: g.query("CALL { MATCH (n) RETURN n } RETURN n"), "unexpected `{`")


CHAIN = (
    "CREATE (:N {id: 1})-[:R]->(:N {id: 2})-[:R]->(:N {id: 3})-[:R]->(:N {id: 4})"
    "-[:R]->(:N {id: 5})",
)


@probe
def variable_length_paths():
    query = "MATCH (:N {id: 1})-[:R*1..3]->(b) RETURN b.id ORDER BY b.id"
    assert rows(graph(*CHAIN), query) == [[2], [3], [4]]


@probe
def shortest_paths():
    # The direct road is longer than the detour.
    roads = graph(
        "CREATE (a:N {id: 1})-[:R {weight: 10}]->(b:N {id: 2}),"
        " (a)-[:R {weight: 1}]->(:N {id: 3})-[:R {weight: 1}]->(b)"
    )
    ids = {node: internal for [internal, node] in rows(roads, "MATCH (n:N) RETURN id(n), n.id")}
    ends = f"({ids[1]}, {ids[2]})"
    weighted = rows(roads, f"CALL issundb.dijkstra{ends}")
    assert [node for _, node, _ in weighted] == [ids[1], ids[3], ids[2]]
    assert {total for _, _, total in weighted} == {2.0}
    fewest = rows(roads, f"CALL issundb.shortestPath{ends}")
    assert [node for _, node in fewest] == [ids[1], ids[2]]


@probe
def graph_algorithms():
    g = graph("CREATE (:N)-[:R]->(:N), (:N)")
    assert rows(g, "CALL issundb.pageRank() YIELD nodeId RETURN count(nodeId)") == [[3]]
    query = "CALL issundb.wcc() YIELD componentId RETURN count(DISTINCT componentId)"
    assert rows(g, query) == [[2]]
    assert rows(g, "CALL issundb.betweenness() YIELD nodeId RETURN count(nodeId)") == [[3]]


def search_graph() -> IssunDB:
    g = IssunDB(new_path())
    g.configure_vector_index(metric="l2")
    g.query(
        "CREATE (:D {id: 1, t: 'a long text that mentions a graph once among many other words'})"
        "-[:R]->(:X {name: 'near'}), (:D {id: 2, t: 'graph databases store a graph'}),"
        " (:D {id: 3, t: 'cooking'})"
    )
    vectors = {1: [1.0, 0.0], 2: [0.0, 9.0], 3: [5.0, 5.0]}
    for internal, node in rows(g, "MATCH (d:D) RETURN id(d), d.id"):
        g.upsert_vector(internal, vectors[node])
    return g


NEAREST = "MATCH (d:D) RETURN d.id ORDER BY vector_dist(d, [1.0, 0.1]) LIMIT 1"


@probe
def vector_index():
    g = search_graph()
    assert "VectorTopK" in g.explain(NEAREST)
    assert rows(g, NEAREST) == [[1]]


@probe
def graph_vector_queries():
    g = search_graph()
    query = (
        "MATCH (d:D) WITH d ORDER BY vector_dist(d, [1.0, 0.1]) LIMIT 1"
        " MATCH (d)-[:R]->(x) RETURN x.name"
    )
    assert rows(g, query) == [["near"]]


@probe
def full_text_index():
    g = search_graph()
    g.create_text_index("D", "t")
    hits = json.loads(g.text_search("graph", label="D", property="t"))
    assert [json.loads(g.get_node(hit["node"]))["id"] for hit in hits] == [2, 1]
    assert hits[0]["score"] > hits[1]["score"]


@probe
def property_indexes():
    g = graph("UNWIND range(1, 50) AS i CREATE (:N {id: i})")
    ranged = "MATCH (n:N) WHERE n.id > 48 RETURN n.id"
    g.query("DROP AUTO INDEX FOR (n:N)")
    assert "LabelScan" in g.explain(ranged)
    g.query("CREATE AUTO INDEX FOR (n:N)")
    assert "NodeRangeScan" in g.explain(ranged)
    assert rows(g, ranged) == [[49], [50]]


@probe
def acid():
    path = new_path()
    g = IssunDB(path)
    failing = "CREATE (:T); CREATE (:T {v: 1 / 0})"
    refused(lambda: g.query(failing), "division by zero")
    assert rows(g, "MATCH (t:T) RETURN count(t)") == [[0]]
    path = new_path()
    # Committed, then the process ends without closing anything.
    elsewhere("import os; db.query('CREATE (:T); CREATE (:T)'); os._exit(0)", path)
    assert rows(IssunDB(path), "MATCH (t:T) RETURN count(t)") == [[2]]


@probe
def on_disk():
    path = new_path()
    elsewhere("db.query('CREATE (:N {name: \"kept\"})')", path)
    assert rows(IssunDB(path), "MATCH (n:N) RETURN n.name") == [["kept"]]


@probe
def embedded():
    # The engine is a library inside this Python process.
    assert importlib.metadata.version("issundb") == "0.1.0a31"
    assert rows(graph(), "RETURN 40 + 2") == [[42]]


@probe
def query_plans():
    assert "LabelScan" in graph("CREATE (:N)").explain("MATCH (n:N) RETURN n")


@probe
def online_backup():
    g = graph("CREATE (:Seed)")
    stop, written = threading.Event(), [0]

    def write():
        while not stop.is_set():
            g.query("CREATE (:W)")
            written[0] += 1

    writer = threading.Thread(target=write)
    writer.start()
    try:
        wait_until(lambda: written[0] > 20)
        before = written[0]
        g.backup(str(folder / "backup.mdb"))
        after = written[0]
        wait_until(lambda: written[0] > after)
    finally:
        stop.set()
        writer.join()
    restored = new_path()
    IssunDB.restore(str(folder / "backup.mdb"), restored)
    [[count]] = rows(IssunDB(restored), "MATCH (w:W) RETURN count(w)")
    assert before <= count <= after + 1


@probe
def bulk_import():
    source = folder / "people.csv"
    source.write_text("name\n" + "".join(f"p{i}\n" for i in range(1000)))
    g = graph(f"COPY Person FROM '{source}'")
    assert rows(g, "MATCH (p:Person) RETURN count(p)") == [[1000]]


@probe
def export():
    g = graph("CREATE (:City {name: 'Malmö'})-[:IN]->(:Country)")
    target = folder / "exported"
    g.query(f"EXPORT DATABASE '{target}'")
    assert "Malmö" in (target / "nodes.jsonl").read_text()
    copy = graph(f"IMPORT DATABASE '{target}'")
    assert rows(copy, "MATCH (a:City)-[:IN]->(:Country) RETURN a.name") == [["Malmö"]]


@probe
def command_line():
    script = 'query CREATE (:N {n: "hello"})\nquery MATCH (x:N) RETURN x.n\nquit\n'
    run = ["docker", "run", "--rm", "-i", *PLATFORM, IMAGE, "issundb-cli", "/tmp/db"]
    done = subprocess.run(run, input=script, capture_output=True, text=True, check=True)
    assert '"hello"' in done.stdout and VERSION in done.stdout, done.stdout


@probe
def server():
    assert json.load(urllib.request.urlopen(f"{BASE}/health"))["version"] == VERSION
    assert query("RETURN 40 + 2") == [[42]]


@probe
def container_image():
    server()  # the server is the project's published image


@probe
def http_api():
    query("CREATE (:Http {v: 7})")
    assert query("MATCH (h:Http) RETURN h.v") == [[7]]


@probe
def authentication():
    # A stranger writes, with no credentials or with made-up ones.
    for headers in ({}, {"Authorization": "Bearer made-up"}):
        assert post(f"{BASE}/v1/query", {"query": "CREATE (:Open)"}, headers).status == 200


@probe
def role_based_access():
    # Every client may also delete everything. There are no users to limit.
    query("CREATE (:Gone)")
    query("MATCH (g:Gone) DELETE g")
    assert query("MATCH (g:Gone) RETURN count(g)") == [[0]]
    create = "CREATE USER reader SET PASSWORD 'pw'"
    refused(lambda: query(create), "400")


@probe
def encryption_in_transit():
    secure = BASE.replace("http://", "https://") + "/health"
    refused(lambda: urllib.request.urlopen(secure, timeout=10), "ssl")


@probe
def mcp_server():
    with container(IMAGE, 8000, *PLATFORM, command=("issundb-mcp",)) as (_, port):
        url = f"http://127.0.0.1:{port}/mcp"
        session = {"Accept": "application/json, text/event-stream"}

        def send(message: dict) -> dict:
            with post(url, {"jsonrpc": "2.0", **message}, session) as reply:
                session.update(
                    {k: v for k, v in reply.headers.items() if k.lower() == "mcp-session-id"}
                )
                if "id" not in message:
                    return {}
                for line in reply:
                    if line.startswith(b"data: {"):
                        return json.loads(line[6:])["result"]
            raise AssertionError("no answer")

        client = {"name": "probe", "version": "1"}
        hello = {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": client}
        start = {"id": 1, "method": "initialize", "params": hello}
        wait_until(lambda: send(start)["serverInfo"]["version"] == VERSION)
        send({"method": "notifications/initialized"})
        call = {"name": "cypher_query", "arguments": {"query": "RETURN 40 + 2 AS n"}}
        answer = send({"id": 2, "method": "tools/call", "params": call})
        assert "42" in answer["content"][0]["text"], answer


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary)
        with container(IMAGE, 7474, *PLATFORM, command=("issundb-rest",)) as (_, main_port):
            BASE = f"http://127.0.0.1:{main_port}"
            wait_until(lambda: urllib.request.urlopen(f"{BASE}/health", timeout=5).read(), 60)
            main("IssunDB", VERSION)
