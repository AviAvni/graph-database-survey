# /// script
# requires-python = ">=3.12"
# dependencies = ["relate-db==1.7.0", "neo4j==6.4.1"]
# ///
"""Confirms Relate features by running them. Uses the relate 1.7.0 command on
the PATH, or downloads it on Linux: uv run probes/probe_relate.py"""

import base64
import importlib.metadata
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import relate
from common import download, free_port, main, probe, refused, wait_until
from neo4j import GraphDatabase

VERSION = "1.7.0"
# Relate reports anonymous usage unless told not to.
os.environ |= {"DO_NOT_TRACK": "1", "RELATE_TELEMETRY": "0"}
RELATE = shutil.which("relate") or download(
    "https://github.com/relatedb/relate/releases/download/v1.7.0/relate-linux-amd64",
    "9568b11f59f7755b77d0d4cb631d221cddedec65c47a3e3d287fa5d2dd5ca1e1",
)
folder: Path


def graph(*setup: str):
    """A new in-memory database after running the setup queries."""
    new = relate.connect(":memory:")
    for query in setup:
        new.execute(query)
    return new


def rows(on, query: str) -> list[list]:
    return [list(dict(row).values()) for row in on.execute(query)]


def command(*arguments: object) -> str:
    done = subprocess.run([RELATE, *map(str, arguments)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr or done.stdout
    return done.stdout


@contextmanager
def serve(store: Path):
    """Runs `relate serve`. Gives a Bolt driver and the HTTP port."""
    bolt_port, http_port = free_port(), free_port()
    options = ["--auth", "relate:secret", "--bolt-identity", "Neo4j/5.26.0"]
    ports = ["--bolt", str(bolt_port), "--http", str(http_port)]
    server = subprocess.Popen(
        [RELATE, "serve", "-d", str(store), *ports, *options],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    try:
        wait_until(lambda: socket.create_connection(("127.0.0.1", bolt_port), 1).close() or True)
        address = f"bolt://127.0.0.1:{bolt_port}"
        with GraphDatabase.driver(address, auth=("relate", "secret")) as driver:
            yield driver, http_port
    finally:
        server.terminate()
        server.wait()


@probe
def property_graph():
    g = graph("CREATE (:A {x: 1})-[:R {y: 2}]->(:B)")
    assert rows(g, "MATCH (a:A)-[r:R]->(:B) RETURN a.x, r.y") == [[1, 2]]


@probe
def typed_schema():
    g = graph("ALTER CURRENT GRAPH TYPE SET {(:City => {name :: STRING NOT NULL})}")
    g.execute("CREATE (:City {name: 'Malmö'})")
    refused(lambda: g.execute("CREATE (:City {name: 5})"), "ConstraintValidationFailed")


@probe
def constraints():
    g = graph(
        "CREATE CONSTRAINT one FOR (p:P) REQUIRE p.id IS UNIQUE",
        "CREATE CONSTRAINT two FOR (p:P) REQUIRE p.id IS NOT NULL",
        "CREATE (:P {id: 1})",
    )
    refused(lambda: g.execute("CREATE (:P {id: 1})"), "uniqueness")
    refused(lambda: g.execute("CREATE (:P {x: 1})"), "requires properties")


@probe
def nested_values():
    g = graph("CREATE (:A {list: [1, 2]})")
    assert rows(g, "MATCH (a:A) RETURN a.list") == [[[1, 2]]]
    refused(lambda: g.execute("CREATE (:A {list: [1, [2, 3]]})"), "InvalidPropertyType")
    refused(lambda: g.execute("CREATE (:A {map: {x: 1}})"), "InvalidPropertyType")


@probe
def temporal_spatial():
    g = graph("CREATE (:A {d: date('2026-12-27'), p: point({latitude: 32, longitude: 34})})")
    query = "MATCH (a:A) RETURN a.d.year, point.distance(a.p, point({latitude: 33, longitude: 34}))"
    year, meters = rows(g, query)[0]
    assert year == 2026 and 110_000 < meters < 112_500


@probe
def opencypher():
    g = graph("UNWIND range(1, 4) AS i MERGE (:N {id: i})", "MATCH (n:N {id: 4}) DELETE n")
    query = "MATCH (n:N) WITH n ORDER BY n.id DESC RETURN collect(n.id), sum(n.id)"
    assert rows(g, query) == [[[3, 2, 1], 6]]


CHAIN = (
    "UNWIND range(1, 5) AS i CREATE (:N {id: i})",
    "MATCH (a:N), (b:N) WHERE b.id = a.id + 1 CREATE (a)-[:R]->(b)",
)


@probe
def gql():
    # INSERT, quantified paths and path selectors come from GQL.
    g = graph("INSERT (:N {id: 1})-[:R]->(:N {id: 2})")
    query = "MATCH ANY SHORTEST (a:N {id: 1})-[:R]->{1,3}(b) RETURN b.id"
    assert rows(g, query) == [[2]]
    # GQL's VALUE definitions need a preview setting.
    refused(lambda: g.execute("VALUE x = 1 RETURN x"), "preview feature")


@probe
def variable_length_paths():
    query = "MATCH (:N {id: 1})-[:R*1..3]->(b) RETURN b.id ORDER BY b.id"
    assert rows(graph(*CHAIN), query) == [[2], [3], [4]]


@probe
def shortest_paths():
    query = (
        "MATCH (a:N {id: 1}), (b:N {id: 5}) MATCH p = shortestPath((a)-[:R*]->(b)) RETURN length(p)"
    )
    assert rows(graph(*CHAIN), query) == [[4]]
    # The direct road is longer than the detour.
    roads = graph(
        "CREATE (a:N {id: 1})-[:R {km: 10}]->(b:N {id: 2}),"
        " (a)-[:R {km: 1}]->(:N {id: 3})-[:R {km: 1}]->(b)"
    )
    query = (
        "MATCH (a:N {id: 1}), (b:N {id: 2}) CALL apoc.algo.dijkstra(a, b, 'R>', 'km')"
        " YIELD path, weight RETURN length(path), weight"
    )
    assert rows(roads, query) == [[2, 2.0]]


@probe
def graph_algorithms():
    listed = [name for [name] in rows(graph(), "SHOW PROCEDURES YIELD name")]
    assert [name for name in listed if ".algo." in name or name.startswith("gds.")] == [
        "apoc.algo.dijkstra"
    ]


@probe
def graph_vector_queries():
    g = graph(
        "CREATE VECTOR INDEX near FOR (d:D) ON (d.v) OPTIONS {indexConfig:"
        " {`vector.dimensions`: 2, `vector.similarity_function`: 'euclidean'}}",
        "CREATE (:D {v: vector([1.0, 0.0], 2, FLOAT32)})-[:R]->(:X {name: 'near'}),"
        " (:D {v: vector([0.0, 9.0], 2, FLOAT32)})-[:R]->(:X {name: 'far'})",
    )
    query = (
        "MATCH (d:D) SEARCH d IN (VECTOR INDEX near FOR [1.0, 0.1] LIMIT 1)"
        " MATCH (d)-[:R]->(x) RETURN x.name"
    )
    assert rows(g, query) == [["near"]]


@probe
def full_text_index():
    g = graph(
        "CREATE FULLTEXT INDEX words FOR (d:D) ON EACH [d.t]",
        "CREATE (:D {id: 1, t: 'one graph among many other words'}),"
        " (:D {id: 2, t: 'graph databases store a graph'}), (:D {id: 3, t: 'cooking'})",
    )
    query = (
        "MATCH (d:D) SEARCH d IN (FULLTEXT INDEX words FOR 'graph' LIMIT 5)"
        " SCORE AS score RETURN d.id ORDER BY score DESC"
    )
    assert rows(g, query) == [[2], [1]]


INDEXED = (
    "UNWIND range(1, 100) AS i CREATE (:N {id: i}); CREATE INDEX ids FOR (n:N) ON (n.id);"
    " CALL db.awaitIndexes(10);"
)


@probe
def property_indexes():
    text = command("-c", INDEXED + " EXPLAIN MATCH (n:N) WHERE n.id > 90 RETURN n.id")
    assert "index" in text.lower().split("explain")[-1] and "seek" in text.lower(), text


@probe
def query_plans():
    assert "Label" in command("-c", "EXPLAIN MATCH (n:N) RETURN n")
    assert "rows" in command("-c", "CREATE (:N); PROFILE MATCH (n:N) RETURN n").lower()


@probe
def acid():
    store = str(folder / "acid")
    connection = relate.connect(store)
    connection.autocommit = False
    connection.execute("CREATE (:T)")
    connection.execute("CREATE (:T)")
    connection.rollback()
    assert rows(connection, "MATCH (t:T) RETURN count(t)") == [[0]]
    connection.execute("CREATE (:T)")
    connection.execute("CREATE (:T)")
    connection.commit()
    connection.close()
    assert rows(relate.connect(store), "MATCH (t:T) RETURN count(t)") == [[2]]


@probe
def in_memory():
    assert rows(graph("CREATE (:N)"), "MATCH (n) RETURN count(n)") == [[1]]


@probe
def durability_settings():
    for mode in ("full", "everysecond", "snapshot"):
        command("-d", folder / f"durability-{mode}", "--durability-mode", mode, "-c", "CREATE (:N)")
    refused(lambda: command("--durability-mode", "other", "-c", "RETURN 1"), "durability")


@probe
def embedded():
    # The engine is a library inside this Python process.
    assert importlib.metadata.version("relate-db") == VERSION
    assert rows(graph(), "RETURN 40 + 2") == [[42]]


@probe
def server():
    with serve(folder / "server") as (driver, _):
        assert driver.execute_query("RETURN 40 + 2 AS n").records[0]["n"] == 42


@probe
def bolt():
    with serve(folder / "bolt") as (driver, _):
        driver.verify_connectivity()
        assert driver.execute_query("UNWIND [1, 2] AS n RETURN sum(n) AS n").records[0]["n"] == 3


@probe
def authentication():
    with serve(folder / "auth") as (driver, _):
        host, port = driver.get_server_info().address[:2]
        with GraphDatabase.driver(f"bolt://{host}:{port}", auth=("relate", "wrong")) as wrong:
            refused(lambda: wrong.execute_query("RETURN 1"), "unauthorized")


@probe
def http_api():
    with serve(folder / "http") as (_, port):
        token = base64.b64encode(b"relate:secret").decode()
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/db/neo4j/query/v2",
            json.dumps({"statement": "RETURN 40 + 2 AS n"}).encode(),
            {
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": f"Basic {token}",
            },
        )
        reply = json.load(urllib.request.urlopen(request, timeout=10))
        assert reply["data"]["values"] == [[42]]


@probe
def concurrent_writers():
    with serve(folder / "writers") as (driver, _):
        driver.execute_query("CREATE (:S {id: 1}), (:S {id: 2})")
        change = "MATCH (s:S {id: $id}) SET s.v = $id"
        with driver.session() as a, driver.session() as b:
            # Both transactions have written before either one commits.
            first, second = a.begin_transaction(), b.begin_transaction()
            first.run(change, id=1).consume()
            second.run(change, id=2).consume()
            first.commit()
            second.commit()
        total = driver.execute_query("MATCH (s:S) RETURN sum(s.v) AS v").records[0]["v"]
        assert total == 3


@probe
def online_backup():
    store, copy = folder / "live", folder / "copy"
    with serve(store) as (driver, _):
        stop, written = threading.Event(), [0]

        def write():
            while not stop.is_set():
                driver.execute_query("CREATE (:W {i: $i})", i=written[0])
                written[0] += 1

        writer = threading.Thread(target=write)
        writer.start()
        try:
            wait_until(lambda: written[0] > 50)
            before = written[0]
            command("clone", store, copy)
            wait_until(lambda: written[0] > before)
        finally:
            stop.set()
            writer.join()
    # The copy holds every write up to one moment, and nothing after it.
    count, last = rows(relate.connect(str(copy)), "MATCH (w:W) RETURN count(w), max(w.i)")[0]
    assert count >= before and last == count - 1


@probe
def bulk_import():
    (folder / "people.csv").write_text("id:ID(P),name:string\n1,Ada\n2,Bo\n")
    (folder / "knows.csv").write_text(":START_ID(P),:END_ID(P)\n1,2\n")
    store = folder / "imported"
    nodes, links = f"P={folder / 'people.csv'}", f"KNOWS={folder / 'knows.csv'}"
    command("import", "-d", store, "--nodes", nodes, "--relationships", links)
    query = "MATCH (a:P)-[:KNOWS]->(b:P) RETURN a.name, b.name"
    assert rows(relate.connect(str(store)), query) == [["Ada", "Bo"]]


@probe
def export():
    source, target = folder / "source", folder / "exported"
    command("-d", source, "-c", "CREATE (:City {name: 'Malmö'})-[:IN]->(:Country)")
    command("clone", source, target, "--to-snapshot-format", "json")
    text = (target / "graph.json").read_text()
    json.loads(text)
    assert "Malmö" in text and "Country" in text


@probe
def command_line():
    assert VERSION in command("--version")
    assert json.loads(command("--json", "-c", "RETURN 40 + 2 AS n"))["data"] == [{"n": 42}]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary)
        main("Relate", VERSION)
