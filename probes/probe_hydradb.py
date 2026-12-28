# /// script
# requires-python = ">=3.12"
# dependencies = ["neo4j==6.4.1"]
# ///
"""Confirms HydraDB features by running them. Needs Docker and openssl:
uv run probes/probe_hydradb.py"""

import datetime
import json
import subprocess
import tempfile
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from common import container, main, probe, refused, wait_until
from neo4j import Driver, GraphDatabase

VERSION = "0.6.0"
IMAGE = (
    f"ghcr.io/hydra-db/hydradb:{VERSION}"
    "@sha256:dad3ed19f3dd4ceb8d2e304a6e2bcc23259faef107aabbfd04c0d93b9caf5ae7"
)
TOKEN = "local-development-token-32-bytes"
folder: Path
db: Driver
node: str
http_port: int
admin_port: int


def published(name: str, port: int) -> int:
    listing = ["docker", "port", name, str(port)]
    address = subprocess.run(listing, check=True, capture_output=True, text=True).stdout
    return int(address.split()[0].rsplit(":", 1)[1])


def connect(port: int, scheme: str = "bolt", token: str = TOKEN) -> Driver:
    driver = GraphDatabase.driver(f"{scheme}://127.0.0.1:{port}", auth=("neo4j", token))
    wait_until(lambda: driver.verify_connectivity() or True, 60)
    return driver


@contextmanager
def hydradb(*options: str):
    """A single node on a local directory inside the container, with usage reports off."""
    settings = {
        "CLOUD_PROVIDER": "local",
        "LOCAL_PATH": "/tmp",
        "GRAPH_AUTH_TOKEN_FILE": "/run/secrets/auth-token",
        "GRAPH_ALLOW_PLAINTEXT": "true",
        "GRAPH_USAGE_REPORT_ENABLED": "false",
    }
    env = [part for key, value in settings.items() for part in ("-e", f"{key}={value}")]
    extra = ["-p", "127.0.0.1::8443", "-p", "127.0.0.1::9090"]
    extra += ["-v", f"{folder / 'token'}:/run/secrets/auth-token:ro"]
    with container(IMAGE, 7687, *extra, *env, *options) as running:
        yield running


def rows(query: str, on: Driver | None = None, **parameters) -> list[list]:
    with (on or db).session() as session:
        return [record.values() for record in session.run(query, parameters)]


@probe
def property_graph():
    rows("CREATE (a:P {id: 1, x: 1})-[:OWNS {y: 2}]->(b:Q {id: 2})")
    assert rows("MATCH (a:P)-[r:OWNS]->(b:Q) RETURN a.x, r.y, b.id") == [[1, 2, 2]]


@probe
def nested_values():
    rows("CREATE (:L {id: 10, list: [1, 2]})")
    assert rows("MATCH (n:L) RETURN n.list") == [[[1, 2]]]
    refused(lambda: rows("CREATE (:L {id: 11, m: {a: 1}})"), "property values support")
    refused(lambda: rows("CREATE (:L {id: 12, l: [[1], [2]]})"), "cannot contain nested lists")


@probe
def temporal_spatial():
    rows("CREATE (:D {id: 20, d: date('2026-12-27')})")
    query = "MATCH (n:D) WHERE n.d > date('2026-01-01') RETURN n.d"
    assert rows(query)[0][0].to_native() == datetime.date(2026, 12, 27)
    point = "CREATE (:D {id: 21, p: point({latitude: 32, longitude: 34})})"
    refused(lambda: rows(point), "property values support")


@probe
def opencypher():
    rows("CREATE (:C {id: 30})-[:NEXT]->(:C {id: 31})")
    rows("MATCH (n:C {id: 30}) SET n.name = 'first'")
    query = "MATCH (n:C) OPTIONAL MATCH (n)-[:NEXT]->(m) RETURN n.id AS id, m.id ORDER BY id"
    assert rows(query) == [[30, 31], [31, None]]
    # Parts of openCypher that are refused.
    refused(lambda: rows("MERGE (n:C {id: 32})"), "only one-hop edge patterns")


@probe
def gql():
    assert rows("FOR x IN [1, 2, 3] FILTER x > 1 RETURN x") == [[2], [3]]
    assert rows("LET a = 41 RETURN a + 1 AS b") == [[42]]
    rows("CREATE (:G {id: 40})-[:G_NEXT]->(:G {id: 41})")
    query = "MATCH ANY SHORTEST (a:G {id: 40})-[:G_NEXT]->{1,3}(b) RETURN b.id"
    assert rows(query) == [[41]]
    # GQL's INSERT statement (feature GD01) does not run.
    refused(lambda: rows("INSERT (:G {id: 42})"), "Invalid input 'I'")


def chain(label: str, first: int) -> None:
    for i in range(first, first + 4):
        rows(f"CREATE (:{label} {{id: {i}}})-[:{label}_R]->(:{label} {{id: {i + 1}}})")


@probe
def variable_length_paths():
    chain("V", 100)
    query = "MATCH (a:V {id: 100})-[:V_R*1..3]->(b) RETURN b.id AS id ORDER BY id"
    assert rows(query) == [[101], [102], [103]]


@probe
def shortest_paths():
    # The direct road is longer than the detour.
    rows("CREATE (:S {id: 200})-[:ROAD {km: 10}]->(:S {id: 201})")
    rows("CREATE (:S {id: 200})-[:ROAD {km: 1}]->(:S {id: 202})")
    rows("CREATE (:S {id: 202})-[:ROAD {km: 1}]->(:S {id: 201})")
    call = "CALL algo.SPpaths({sourceNode: 200, targetNode: 201, relTypes: ['ROAD'], maxLen: 5"
    [[path]] = rows(call + "}) YIELD path RETURN path")
    assert len(path.relationships) == 1
    assert rows(call + ", weightProp: 'km'}) YIELD path, pathWeight RETURN pathWeight") == [[2]]


@probe
def graph_algorithms():
    rows("CREATE (:A {id: 300})-[:A_R]->(:A {id: 301})")
    degrees = "CALL algo.degree({label: 'A', relTypes: ['A_R']}) YIELD node, degree"
    assert sorted(rows(degrees + " RETURN node.id, degree")) == [[300, 1], [301, 1]]
    # The centrality algorithms need the indexer to have built the topology.
    indexer = "/usr/local/bin/graph-indexer > /tmp/indexer.log 2>&1"
    subprocess.run(["docker", "exec", "-d", node, "sh", "-c", indexer], check=True)
    wait_until(lambda: rows("CALL gds.graph.project('g', 'A', 'A_R')"), 60)
    ranks = dict(rows("CALL gds.pageRank.stream('g') YIELD nodeId, score"))
    assert ranks[301] > ranks[300]
    assert len(rows("CALL gds.betweenness.stream('g') YIELD nodeId, score")) == 2
    wcc = "CALL gds.wcc.stream('g') YIELD nodeId, componentId"
    refused(lambda: rows(wcc), "no procedure with the name `gds.wcc.stream`")


@probe
def query_plans():
    rows("CREATE (:E {id: 400, s: 'x'})")
    [[plan]] = rows("EXPLAIN MATCH (n:E {s: 'x'}) RETURN n.id")
    assert "VertexScan" in plan and "access=property-point" in plan, plan


@probe
def acid():
    with db.session() as session:
        transaction = session.begin_transaction()
        transaction.run("CREATE (:T {id: 500})").consume()
        second = "CREATE (:T {id: 501})"
        refused(lambda: transaction.run(second).consume(), "single-statement transactions")
    # The first statement had already committed, and rolling back did not undo it.
    assert rows("MATCH (n:T) RETURN n.id") == [[500]]


@probe
def on_disk():
    with hydradb() as (name, port):
        with connect(port) as driver:
            rows("CREATE (:K {id: 1})", driver)
        subprocess.run(["docker", "restart", "-t", "5", name], check=True, capture_output=True)
        with connect(published(name, 7687)) as driver:
            assert rows("MATCH (n:K) RETURN n.id", driver) == [[1]]


@probe
def server():
    assert db.get_server_info().agent.startswith("Neo4j/"), db.get_server_info().agent
    assert rows("RETURN 42 AS n") == [[42]]


@probe
def container_image():
    command = ["docker", "exec", node, "ls", "/usr/local/bin/graph-node"]
    subprocess.run(command, check=True, capture_output=True)


@probe
def bolt():
    assert db.get_server_info().protocol_version[0] == 5
    assert rows("RETURN $n AS n", n=7) == [[7]]


def post(token: str, query: str) -> dict:
    request = urllib.request.Request(
        f"http://127.0.0.1:{http_port}/v1/graphs/default/query",
        json.dumps({"cell_id": "cell-0", "query": query}).encode(),
        {"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    return json.load(urllib.request.urlopen(request, timeout=20))


@probe
def http_api():
    assert post(TOKEN, "RETURN 42 AS n")["rows"] == [[{"type": "integer", "value": 42}]]


@probe
def authentication():
    refused(lambda: post("wrong-token", "RETURN 1 AS n"), "401")
    with GraphDatabase.driver(db_address, auth=("neo4j", "wrong-token")) as wrong:
        refused(lambda: rows("RETURN 1 AS n", wrong), "unauthorized")


@probe
def encryption_in_transit():
    key, certificate = folder / "tls.key", folder / "tls.crt"
    command = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1"]
    command += ["-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"]
    command += ["-addext", "basicConstraints=critical,CA:FALSE"]
    command += ["-keyout", str(key), "-out", str(certificate)]
    subprocess.run(command, check=True, capture_output=True)
    key.chmod(0o644)
    options = ["-v", f"{certificate}:/tls.crt:ro", "-v", f"{key}:/tls.key:ro"]
    options += ["-e", "GRAPH_ALLOW_PLAINTEXT=false"]
    options += ["-e", "GRAPH_TLS_CERTIFICATE=/tls.crt", "-e", "GRAPH_TLS_PRIVATE_KEY=/tls.key"]
    with hydradb(*options) as (_, port):
        with connect(port, "bolt+ssc") as driver:
            assert driver.get_server_info().protocol_version[0] == 5
            assert rows("RETURN 1 AS n", driver) == [[1]]
        with GraphDatabase.driver(f"bolt://127.0.0.1:{port}", auth=("neo4j", TOKEN)) as plain:
            refused(plain.verify_connectivity, "does not support communication")


@probe
def metrics():
    url = f"http://127.0.0.1:{admin_port}/metrics"

    def completed() -> int:
        text = urllib.request.urlopen(url, timeout=10).read().decode()
        lines = dict(line.rsplit(" ", 1) for line in text.splitlines() if line[:1] != "#")
        return int(lines["graph_query_completed"])

    before = completed()
    rows("RETURN 1 AS n")
    wait_until(lambda: completed() > before)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary)
        (folder / "token").write_text(TOKEN + "\n")
        (folder / "token").chmod(0o644)
        with hydradb() as (node, bolt_port):
            http_port, admin_port = published(node, 8443), published(node, 9090)
            db_address = f"bolt://127.0.0.1:{bolt_port}"
            db = connect(bolt_port)
            main("HydraDB", VERSION)
