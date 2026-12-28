# /// script
# requires-python = ">=3.12"
# dependencies = ["grafeo==0.6.4", "neo4j==6.4.1"]
# ///
"""Confirms Grafeo features by running them. Needs Docker for the server and Linux
for the downloaded command: uv run probes/probe_grafeo.py"""

import importlib.metadata
import json
import platform
import socket
import ssl
import subprocess
import tarfile
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

import grafeo
from common import container, download, main, probe, refused, wait_until
from neo4j import GraphDatabase, bearer_auth

VERSION = "0.6.4"
IMAGE = (
    f"grafeo/grafeo-server:{VERSION}-full"
    "@sha256:714bde0e9016872c8fd25755f16a1f8aee50ef67d2aa6f4522be65b101a1fe26"
)
RELEASES = {
    "x86_64": "1ebbfc7d9f5e1a17977cc2a7512348b97496cc0c78323c8ac5425bae61b4cea3",
    "aarch64": "28a1885c528624b291a7ef8b18d7e7149b26f5566b2e09c73ee114e46f561dc2",
}
SETTINGS = {
    "GRAFEO_AUTH_TOKEN": "secret",
    "GRAFEO_AUDIT": "true",
    "GRAFEO_BACKUP_DIR": "/data/backups",
    # A primary records changes, which the change stream sends out.
    "GRAFEO_REPLICATION_MODE": "primary",
}
OPTIONS = tuple(part for key, value in SETTINGS.items() for part in ("-e", f"{key}={value}"))
folder: Path
CLI: Path
NAME: str
BASE: str


def install() -> Path:
    machine = platform.machine()
    name = f"grafeo-v{VERSION}-{machine}-unknown-linux-gnu"
    url = f"https://github.com/GrafeoDB/grafeo/releases/download/v{VERSION}/{name}.tar.gz"
    with tarfile.open(download(url, RELEASES[machine])) as archive:
        archive.extractall(folder, filter="data")
    return folder / name / "grafeo"


def graph(*setup: str, **options):
    """A new in-memory database after running the setup queries."""
    new = grafeo.GrafeoDB(**options)
    for query in setup:
        new.execute(query)
    return new


def rows(on, query: str) -> list[list]:
    return [list(row.values()) for row in on.execute(query)]


def command(*arguments: object) -> str:
    done = subprocess.run([CLI, *map(str, arguments)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr or done.stdout
    return done.stdout


def request(url: str, body: dict | None = None, token: str | None = "secret", **options):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None if body is None else json.dumps(body).encode()
    return urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=20, **options)


def call(path: str, body: dict | None = None, token: str | None = "secret") -> dict:
    """A call to the server. An error carries the server's own message."""
    try:
        return json.load(request(BASE + path, body, token))
    except urllib.error.HTTPError as error:
        raise AssertionError(f"{error.code} {error.read().decode()}") from None


def query(text: str, token: str | None = "secret", **more) -> list[list]:
    return call("/query", {"query": text, **more}, token)["rows"]


@probe
def property_graph():
    g = graph("INSERT (:A {x: 1})-[:R {y: 2}]->(:B)")
    assert rows(g, "MATCH (a:A)-[r:R]->(:B) RETURN a.x, r.y") == [[1, 2]]


@probe
def rdf():
    g = grafeo.GrafeoDB()
    g.execute_sparql("INSERT DATA { <http://a> <http://b> <http://c> }")
    answer = list(g.execute_sparql("SELECT ?o WHERE { <http://a> <http://b> ?o }"))
    assert "http://c" in repr(answer)


@probe
def typed_schema():
    g = graph("CREATE NODE TYPE City (name STRING NOT NULL)", "INSERT (:City {name: 'Malmö'})")
    refused(lambda: g.execute("INSERT (:City {name: 5})"), "expects string")


@probe
def constraints():
    g = grafeo.GrafeoDB()
    g.execute_cypher("CREATE CONSTRAINT FOR (p:P) REQUIRE p.id IS UNIQUE")
    g.execute_cypher("CREATE CONSTRAINT FOR (p:P) REQUIRE p.id IS NOT NULL")
    g.execute("INSERT (:P {id: 1})")
    refused(lambda: g.execute("INSERT (:P {id: 1})"), "unique constraint violation")
    refused(lambda: g.execute("INSERT (:P {x: 1})"), "not null constraint")


@probe
def nested_values():
    g = graph("INSERT (:A {list: [1, [2, 3]], map: {x: [4]}})")
    assert rows(g, "MATCH (a:A) RETURN a.list, a.map") == [[[1, [2, 3]], {"x": [4]}]]


@probe
def opencypher():
    g = grafeo.GrafeoDB()
    g.execute_cypher("UNWIND range(1, 4) AS i MERGE (:N {id: i})")
    g.execute_cypher("MATCH (n:N {id: 4}) DELETE n")
    text = "MATCH (n:N) WITH n ORDER BY n.id DESC RETURN collect(n.id) AS ids, sum(n.id) AS s"
    assert list(g.execute_cypher(text)) == [{"ids": [3, 2, 1], "s": 6}]


@probe
def gql():
    g = graph("INSERT (:N {id: 1})-[:R]->(:N {id: 2})")
    text = "MATCH ANY SHORTEST (a:N {id: 1})-[:R]->{1,3}(b) RETURN b.id"
    assert rows(g, text) == [[2]]


@probe
def other_languages():
    g = graph("INSERT (:N {id: 1})")
    assert list(g.execute_gremlin("g.V().count()")) == [{"count": 1}]
    assert list(g.execute_graphql("query { N(id: 1) { id } }")) == [{"id": 1}]
    sql = "SELECT * FROM GRAPH_TABLE (MATCH (n:N) COLUMNS (n.id AS id))"
    assert list(g.execute_sql(sql)) == [{"id": 1}]
    rdf()


CHAIN = (
    "INSERT (:N {id: 1})-[:R]->(:N {id: 2})-[:R]->(:N {id: 3})-[:R]->(:N {id: 4})"
    "-[:R]->(:N {id: 5})",
)


@probe
def variable_length_paths():
    text = "MATCH (:N {id: 1})-[:R]->{1,3}(b) RETURN b.id ORDER BY b.id"
    assert rows(graph(*CHAIN), text) == [[2], [3], [4]]


@probe
def shortest_paths():
    text = "MATCH p = ANY SHORTEST (:N {id: 1})-[:R]->+(:N {id: 5}) RETURN length(p)"
    assert rows(graph(*CHAIN), text) == [[4]]
    # The direct road is longer than the detour.
    roads = graph(
        "INSERT (:N {id: 1})-[:R {km: 10}]->(:N {id: 2})",
        "MATCH (a:N {id: 1}), (b:N {id: 2})"
        " INSERT (a)-[:R {km: 1}]->(:N {id: 3})-[:R {km: 1}]->(b)",
    )
    ids = dict(rows(roads, "MATCH (n:N) RETURN n.id, id(n)"))
    [[distance]] = rows(
        roads,
        f"CALL grafeo.dijkstra({ids[1]}, {ids[2]}, 'km') YIELD distance RETURN distance",
    )
    assert distance == 2


@probe
def graph_algorithms():
    g = graph("INSERT (:N)-[:R]->(:N), (:N)")
    text = "CALL grafeo.pagerank() YIELD node_id RETURN count(node_id)"
    assert rows(g, text) == [[3]]
    text = "CALL grafeo.connected_components() YIELD component_id"
    assert rows(g, text + " RETURN count(DISTINCT component_id)") == [[2]]
    text = "CALL grafeo.betweenness_centrality() YIELD node_id RETURN count(node_id)"
    assert rows(g, text) == [[3]]


def search_graph():
    return graph(
        "INSERT (:D {id: 1, v: vector([1.0, 0.0]),"
        " t: 'a long text that mentions a graph once among many other words'})"
        "-[:R]->(:X {name: 'near'}),"
        " (:D {id: 2, v: vector([0.0, 9.0]), t: 'graph databases store a graph'}),"
        " (:D {id: 3, v: vector([5.0, 5.0]), t: 'cooking'})"
    )


NEAREST = "CALL grafeo.search.vector('D', 'v', vector([1.0, 0.1]), 1) YIELD node_id "


@probe
def vector_index():
    g = search_graph()
    refused(lambda: g.execute(NEAREST + "RETURN node_id"), "no vector index")
    g.execute("CREATE VECTOR INDEX near ON :D(v) DIMENSION 2 METRIC 'euclidean'")
    assert rows(g, NEAREST + "MATCH (d:D) WHERE id(d) = node_id RETURN d.id") == [[1]]


@probe
def graph_vector_queries():
    g = search_graph()
    g.execute("CREATE VECTOR INDEX near ON :D(v) DIMENSION 2 METRIC 'euclidean'")
    text = NEAREST + "MATCH (d:D)-[:R]->(x) WHERE id(d) = node_id RETURN x.name"
    assert rows(g, text) == [["near"]]


@probe
def full_text_index():
    g = search_graph()
    g.execute("CREATE INDEX words FOR (d:D) ON (d.t) USING TEXT")
    text = "CALL grafeo.search.text('D', 't', 'graph', 5) YIELD node_id, score"
    text += " MATCH (d:D) WHERE id(d) = node_id RETURN d.id ORDER BY score DESC"
    assert rows(g, text) == [[2], [1]]


@probe
def time_travel():
    g = graph("INSERT (:P {v: 1})", history_retention="forever")
    then = g.current_epoch()
    g.execute("MATCH (p:P) SET p.v = 2")
    assert list(g.execute_as_of("MATCH (p:P) RETURN p.v AS v", then)) == [{"v": 1}]
    assert rows(g, "MATCH (p:P) RETURN p.v") == [[2]]


@probe
def acid():
    g = grafeo.GrafeoDB(str(folder / "acid"))
    transaction = g.begin_transaction()
    transaction.execute("INSERT (:T)")
    transaction.execute("INSERT (:T)")
    transaction.rollback()
    assert rows(g, "MATCH (t:T) RETURN count(t)") == [[0]]
    transaction = g.begin_transaction()
    transaction.execute("INSERT (:T)")
    transaction.execute("INSERT (:T)")
    transaction.commit()
    g.close()
    assert rows(grafeo.GrafeoDB(str(folder / "acid")), "MATCH (t:T) RETURN count(t)") == [[2]]
    # By default the log is flushed in batches, not at each commit.
    assert call("/system/resources")["defaults"]["wal_durability"] == "batch"


@probe
def isolation_level():
    g = graph("INSERT (:N {v: 1})")
    reader = g.begin_transaction()
    assert list(reader.execute("MATCH (n:N) RETURN n.v AS v")) == [{"v": 1}]
    g.execute("MATCH (n:N) SET n.v = 2")
    assert list(reader.execute("MATCH (n:N) RETURN n.v AS v")) == [{"v": 1}]
    reader.rollback()
    refused(lambda: g.begin_transaction(isolation_level="serializable"), "not available yet")


@probe
def concurrent_writers():
    g = graph("INSERT (:S {id: 1}), (:S {id: 2})")
    first, second = g.begin_transaction(), g.begin_transaction()
    first.execute("MATCH (s:S {id: 1}) SET s.v = 1")
    second.execute("MATCH (s:S {id: 2}) SET s.v = 2")
    first.commit()
    second.commit()
    assert rows(g, "MATCH (s:S) RETURN sum(s.v)") == [[3]]


@probe
def durability_settings():
    for mode in ("sync", "batch", "nosync"):
        options = {"wal_durability": mode}
        body = {"name": f"d-{mode}", "storage_mode": "Persistent", "options": options}
        assert call("/db", body)["persistent"]
    body = {"name": "d-other", "storage_mode": "Persistent", "options": {"wal_durability": "x"}}
    refused(lambda: call("/db", body), "invalid wal_durability")


@probe
def in_memory():
    g = graph("INSERT (:N)")
    assert not g.is_persistent and g.path is None


@probe
def on_disk():
    g = grafeo.GrafeoDB(str(folder / "disk"))
    g.execute("INSERT (:N {name: 'kept'})")
    g.close()
    assert rows(grafeo.GrafeoDB(str(folder / "disk")), "MATCH (n:N) RETURN n.name") == [["kept"]]


@probe
def embedded():
    # The engine is a library inside this Python process.
    assert importlib.metadata.version("grafeo") == VERSION
    assert rows(graph(), "RETURN 40 + 2") == [[42]]


@probe
def query_plans():
    g = graph("INSERT (:N)")
    assert "NodeScan" in str(list(g.execute("EXPLAIN MATCH (n:N) RETURN n")))
    assert "rows=1" in str(list(g.execute("PROFILE MATCH (n:N) RETURN n")))


@probe
def online_backup():
    g = grafeo.GrafeoDB(str(folder / "live"))
    stop, written = threading.Event(), [0]

    def write():
        while not stop.is_set():
            g.execute("INSERT (:W)")
            written[0] += 1

    writer = threading.Thread(target=write)
    writer.start()
    try:
        wait_until(lambda: written[0] > 50)
        before = written[0]
        g.backup_full(str(folder / "backups"))
        after = written[0]
        wait_until(lambda: written[0] > after)
    finally:
        stop.set()
        writer.join()
    command("backup", "restore-to-epoch", folder / "backups", "--epoch", 10**9, "-o",
            folder / "restored")  # fmt: skip
    [[count]] = rows(grafeo.GrafeoDB(str(folder / "restored")), "MATCH (w:W) RETURN count(w)")
    assert before <= count <= after + 1


@probe
def bulk_import():
    people, knows = folder / "people.csv", folder / "knows.csv"
    people.write_text("id,name\n1,Ada\n2,Bo\n")
    knows.write_text("src,dst\n1,2\n")
    g = grafeo.GrafeoDB()
    g.load_nodes_csv(people, "Person", types={"id": "int64"})
    g.load_edges_csv(
        knows, "KNOWS", source=("Person", "id", "src"), target=("Person", "id", "dst"),
        types={"src": "int64", "dst": "int64"},
    )  # fmt: skip
    assert rows(g, "MATCH (a)-[:KNOWS]->(b) RETURN a.name, b.name") == [["Ada", "Bo"]]


@probe
def export():
    source = folder / "source"
    g = grafeo.GrafeoDB(str(source))
    g.execute("INSERT (:City {name: 'Malmö'})-[:IN_COUNTRY]->(:Country)")
    g.close()
    command("data", "dump", source, "-o", folder / "dump.jsonl")
    lines = [json.loads(line) for line in (folder / "dump.jsonl").read_text().splitlines()]
    assert sorted(line["type"] for line in lines) == ["edge", "node", "node"]
    command("data", "dump", source, "-o", folder / "dump.graphml", "--export-format", "graphml")
    assert "Malmö" in (folder / "dump.graphml").read_text()
    command("data", "load", folder / "dump.jsonl", folder / "copy")
    text = "MATCH (a:City)-[:IN_COUNTRY]->(:Country) RETURN a.name"
    assert rows(grafeo.GrafeoDB(str(folder / "copy")), text) == [["Malmö"]]


@probe
def command_line():
    assert VERSION in command("--version")
    command("init", folder / "cli")
    command("query", folder / "cli", "INSERT (:N {n: 'hello'})")
    assert "hello" in command("--format", "json", "query", folder / "cli", "MATCH (x:N) RETURN x.n")


@probe
def server():
    assert call("/health")["version"] == VERSION
    assert query("RETURN 40 + 2") == [[42]]


@probe
def container_image():
    server()  # the server is the project's published image


@probe
def http_api():
    query("INSERT (:Http {v: 7})")
    assert query("MATCH (h:Http) RETURN h.v") == [[7]]


@probe
def bolt():
    with container(IMAGE, 7687, *OPTIONS) as (_, port):
        address = f"bolt://127.0.0.1:{port}"
        with GraphDatabase.driver(address, auth=bearer_auth("secret")) as driver:
            wait_until(lambda: driver.verify_connectivity() or True)
            assert driver.execute_query("RETURN 40 + 2 AS n").records[0]["n"] == 42


@probe
def authentication():
    refused(lambda: query("RETURN 1", token=None), "401")
    refused(lambda: query("RETURN 1", token="wrong"), "401")


@probe
def role_based_access():
    def token(name: str, role: str, databases: list) -> str:
        scope = {"role": role, "databases": databases}
        return call("/admin/tokens", {"name": name, "scope": scope})["token"]

    call("/db", {"name": "other"})
    reader = token("reader", "read-only", [])
    writer = token("writer", "read-write", ["other"])
    assert query("RETURN 1", reader) == [[1]]
    refused(lambda: query("INSERT (:X)", reader), "permission denied")
    query("INSERT (:X)", writer, database="other")
    refused(lambda: query("RETURN 1", writer), "not authorized for database")


@probe
def metrics():
    text = request(BASE + "/metrics").read().decode()
    assert "# TYPE grafeo_nodes_total gauge" in text


@probe
def audit_log():
    refused(lambda: query("RETURN 1", token="not-the-token"), "401")

    def logged() -> bool:
        log = subprocess.run(["docker", "logs", NAME], capture_output=True, text=True, check=True)
        return '"event":"auth_failure"' in log.stdout + log.stderr

    wait_until(logged)


@probe
def change_stream():
    since = call("/db/default/changes?since=0")["server_epoch"] + 1
    with request(f"{BASE}/db/default/changes/stream?since={since}") as stream:
        # The write comes after the subscription.
        query("INSERT (:Streamed {v: 'live'})")
        for line in stream:
            if line.startswith(b"data:"):
                assert json.loads(line[5:])["labels"] == ["Streamed"]
                return
    raise AssertionError("no change arrived")


@probe
def visual_interface():
    page = request(BASE + "/studio/").read().decode().lower()
    assert "<html" in page and "grafeo" in page


@probe
def encryption_in_transit():
    script = (
        "openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=localhost"
        " -keyout /tmp/key.pem -out /tmp/cert.pem 2>/dev/null && exec grafeo-server"
    )
    options = (
        "-e", "GRAFEO_AUTH_TOKEN=secret", "-e", "GRAFEO_PORT=7475",
        "-e", "GRAFEO_GWP=false", "-e", "GRAFEO_BOLT=false",
        "-e", "GRAFEO_TLS_CERT=/tmp/cert.pem", "-e", "GRAFEO_TLS_KEY=/tmp/key.pem",
        "--entrypoint", "sh",
    )  # fmt: skip
    with container(IMAGE, 7475, *options, command=("-c", script)) as (_, port):
        unchecked = ssl.create_default_context()
        unchecked.check_hostname, unchecked.verify_mode = False, ssl.CERT_NONE
        secure = f"https://127.0.0.1:{port}/health"
        wait_until(lambda: urllib.request.urlopen(secure, context=unchecked, timeout=5).read())
        with socket.create_connection(("127.0.0.1", port), timeout=5) as plain:
            plain.sendall(b"GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n")
            assert plain.recv(2) == b"\x15\x03", "expected a TLS alert for plain HTTP"


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary)
        CLI = install()
        with container(IMAGE, 7474, *OPTIONS) as (NAME, main_port):
            BASE = f"http://127.0.0.1:{main_port}"
            wait_until(lambda: call("/health"), 60)
            main("Grafeo", VERSION)
