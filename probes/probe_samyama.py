# /// script
# requires-python = ">=3.12"
# dependencies = ["redis==8.2.1"]
# ///
"""Confirms Samyama features by running them. Needs Docker and openssl:
uv run probes/probe_samyama.py"""

import gzip
import hashlib
import http.client
import json
import os
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from common import container, main, probe, refused, wait_until
from redis import Redis

VERSION = "1.21.0"
IMAGE = (
    f"ghcr.io/samyama-ai/samyama-graph:{VERSION}"
    "@sha256:1b10b4ed88c6eaef5161157f236d3ce41cea7598bff81f2a389be1bad170eb25"
)
folder: Path


def published(name: str, port: int) -> int:
    listing = ["docker", "port", name, str(port)]
    address = subprocess.run(listing, check=True, capture_output=True, text=True).stdout
    return int(address.split()[0].rsplit(":", 1)[1])


class Server:
    def __init__(self, name: str, scheme: str = "http", token: str = "", tls=None):
        self.name, self.scheme, self.token, self.tls = name, scheme, token, tls

    def request(self, path: str, body: dict | None = None, raw: bool = False):
        url = f"{self.scheme}://127.0.0.1:{published(self.name, 8080)}{path}"
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(url, data, headers)
        try:
            with urllib.request.urlopen(request, timeout=30, context=self.tls) as reply:
                content = reply.read()
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"{error.code} {error.read().decode()}") from None
        return content if raw else json.loads(content)

    def rows(self, query: str, **body) -> list:
        return self.request("/api/query", {"query": query, **body})["records"]

    def resp(self, **options) -> Redis:
        return Redis(port=published(self.name, 6379), decode_responses=True, protocol=2, **options)


db: Server


@contextmanager
def samyama(*arguments: str, options: tuple[str, ...] = (), **server):
    command = ("/usr/local/bin/samyama", "--host", "0.0.0.0", "--data-path", "/data", *arguments)
    ports = ("-p", "127.0.0.1::6379")
    with container(IMAGE, 8080, *ports, *options, command=command) as (name, _):
        running = Server(name, **server)
        # A server with credentials refuses the status call, which still means it is up.
        wait_until(lambda: answers(running), 60)
        yield running


def answers(server: Server) -> bool:
    try:
        server.request("/api/status")
    except RuntimeError as error:
        return str(error).startswith("401")
    return True


@probe
def property_graph():
    db.rows("CREATE (:PA {x: 1})-[:OWNS {y: 2}]->(:PB)")
    assert db.rows("MATCH (a:PA)-[r:OWNS]->(:PB) RETURN a.x, r.y") == [[1, 2]]


@probe
def rdf():
    db.rows("CREATE (:Rdf {name: 'Ada'})")
    ask = 'ASK { ?s ?p "Ada" }'
    assert db.request("/api/sparql", {"query": ask})["boolean"] is True
    # The graph read as RDF can only be queried.
    insert = "INSERT DATA { <urn:a> <urn:b> <urn:c> }"
    refused(lambda: db.request("/api/sparql", {"query": insert}), "400")
    construct = "CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o }"
    refused(lambda: db.request("/api/sparql", {"query": construct}), "not evaluated yet")


@probe
def typed_schema():
    refused(
        lambda: db.rows("CREATE CONSTRAINT FOR (n:Typed) REQUIRE n.v IS :: STRING"),
        "expected constraint_modern",
    )
    db.rows("CREATE (:Typed {v: 1}), (:Typed {v: 'text'})")
    assert db.rows("MATCH (n:Typed) RETURN count(n.v)") == [[2]]


@probe
def constraints():
    db.rows("CREATE CONSTRAINT FOR (n:U) REQUIRE n.id IS UNIQUE")
    db.rows("CREATE (:U {id: 1})")
    refused(lambda: db.rows("CREATE (:U {id: 1})"), "constraint violation")
    # There is no other rule.
    refused(
        lambda: db.rows("CREATE CONSTRAINT FOR (n:U) REQUIRE n.name IS NOT NULL"),
        "expected constraint_modern",
    )


@probe
def nested_values():
    db.rows("CREATE (:Nest {list: [1, [2, 3]], map: {x: {y: 1}}})")
    query = "MATCH (n:Nest) RETURN n.list, n.map.x.y"
    assert db.rows(query) == [[[1, [2, 3]], 1]]


@probe
def temporal_spatial():
    db.rows("CREATE (:Geo {d: date('2026-12-27'), p: point({latitude: 32, longitude: 34})})")
    query = (
        "MATCH (n:Geo) RETURN n.d.year,"
        " point.distance(n.p, point({latitude: 33, longitude: 34})), valueType(n.p)"
    )
    [[year, meters, kind]] = db.rows(query)
    assert year == 2026 and 110_000 < meters < 112_500
    assert kind == "MAP", "a point is a type of its own now"


@probe
def opencypher():
    db.rows("UNWIND range(1, 4) AS i MERGE (:Cy {id: i})")
    db.rows("MERGE (:Cy {id: 1})")
    db.rows("MATCH (n:Cy {id: 4}) DELETE n")
    query = "MATCH (n:Cy) WITH n ORDER BY n.id DESC RETURN collect(n.id), sum(n.id)"
    assert db.rows(query) == [[[3, 2, 1], 6]]


def chain(label: str) -> None:
    db.rows(f"UNWIND range(1, 5) AS i CREATE (:{label} {{id: i}})")
    db.rows(f"MATCH (a:{label}), (b:{label}) WHERE b.id = a.id + 1 CREATE (a)-[:NEXT]->(b)")


@probe
def variable_length_paths():
    chain("Var")
    query = "MATCH (:Var {id: 1})-[:NEXT*1..3]->(b) RETURN b.id ORDER BY b.id"
    assert db.rows(query) == [[2], [3], [4]]


@probe
def shortest_paths():
    chain("Short")
    query = "MATCH p = shortestPath((a:Short {id: 1})-[:NEXT*]->(b:Short {id: 5})) RETURN length(p)"
    assert db.rows(query) == [[4]]
    # The direct road is longer than the detour.
    db.rows("CREATE (a:Town {id: 1})-[:ROAD {km: 10}]->(b:Town {id: 2})")
    db.rows(
        "MATCH (a:Town {id: 1}), (b:Town {id: 2})"
        " CREATE (a)-[:ROAD {km: 1}]->(:Town {id: 3})-[:ROAD {km: 1}]->(b)"
    )
    [[start, end]] = db.rows("MATCH (a:Town {id: 1}), (b:Town {id: 2}) RETURN id(a), id(b)")
    query = f"CALL algo.weightedPath({start}, {end}, 'km') YIELD path, cost RETURN path, cost"
    [[path, cost]] = db.rows(query)
    assert len(path) == 3 and cost == 2


@probe
def graph_algorithms():
    db.rows("CREATE (:Al {id: 1})-[:AL]->(:Al {id: 2}), (:Al {id: 3})")
    ranks = "CALL algo.pageRank('Al', 'AL') YIELD node, score RETURN count(node)"
    assert db.rows(ranks) == [[3]]
    parts = "CALL algo.wcc('Al', 'AL') YIELD node, componentId RETURN count(DISTINCT componentId)"
    assert db.rows(parts) == [[2]]
    groups = "CALL algo.louvain('Al', 'AL') YIELD node, communityId RETURN count(node)"
    assert db.rows(groups) == [[3]]


def vector_data(label: str) -> None:
    db.rows(
        f"CREATE VECTOR INDEX {label}_i FOR (d:{label}) ON (d.v)"
        " OPTIONS {dimensions: 2, similarity: 'cosine'}"
    )
    db.rows(
        f"CREATE (:{label} {{id: 1, v: [1.0, 0.0]}})-[:HAS]->(:X {{name: 'near'}}),"
        f" (:{label} {{id: 2, v: [0.0, 1.0]}})-[:HAS]->(:X {{name: 'far'}})"
    )


def nearest(label: str) -> str:
    return f"CALL db.index.vector.queryNodes('{label}', 'v', [0.9, 0.1], 1) YIELD node "


@probe
def vector_index():
    vector_data("Vec")
    assert db.rows(nearest("Vec") + "RETURN node.id") == [[1]]
    # The search goes through the index: without one it is refused.
    refused(lambda: db.rows(nearest("Nothing") + "RETURN node"), "no vector index")


@probe
def graph_vector_queries():
    vector_data("Mix")
    query = nearest("Mix") + "MATCH (node)-[:HAS]->(x) RETURN x.name"
    assert db.rows(query) == [["near"]]


@probe
def full_text_index():
    db.rows("CREATE FULLTEXT INDEX words FOR (d:Doc) ON (d.t)")
    db.rows(
        "CREATE (:Doc {id: 1, t: 'one graph among many other words here'}),"
        " (:Doc {id: 2, t: 'graph databases store a graph'}), (:Doc {id: 3, t: 'cooking'})"
    )
    query = (
        "CALL db.index.fulltext.queryNodes('words', 'graphs') YIELD node, score"
        " RETURN node.id ORDER BY score DESC"
    )
    assert db.rows(query) == [[2], [1]]


@probe
def property_indexes():
    db.rows("CREATE INDEX ON :Ix(v)")
    db.rows("UNWIND range(1, 100) AS i CREATE (:Ix {v: i})")
    query = "MATCH (n:Ix) WHERE n.v > 90 RETURN count(n)"
    assert "IndexScan" in db.rows("EXPLAIN " + query)[0][0]
    assert db.rows(query) == [[10]]


@probe
def query_plans():
    db.rows("CREATE (:Plan)")
    assert "Scan" in db.rows("EXPLAIN MATCH (n:Plan) RETURN n")[0][0]
    assert "Execution time" in db.rows("PROFILE MATCH (n:Plan) RETURN n")[0][0]


@probe
def time_travel():
    db.rows("CREATE (:Past {id: 1, valid_from: date('2020-01-01')})")
    query = "MATCH (n:Past) AS OF date('2021-01-01') RETURN count(n)"
    assert db.rows(query) == [[1]]
    # AS OF filters on the properties. It does not read an earlier state of the database.
    db.rows("MATCH (n:Past) DELETE n")
    assert db.rows(query) == [[0]]


@probe
def acid():
    count = "MATCH (n:Tx) RETURN count(n)"
    for end, left in (("rollback", 0), ("commit", 2)):
        transaction = db.request("/api/tx/begin", {})["tx"]
        db.rows("CREATE (:Tx)", tx=transaction)
        db.rows("CREATE (:Tx)", tx=transaction)
        db.request(f"/api/tx/{transaction}/{end}", {})
        assert db.rows(count) == [[left]]


@probe
def concurrent_writers():
    holder = db.resp(single_connection_client=True)
    holder.execute_command("GRAPH.BEGIN", "default")
    write = ("GRAPH.QUERY", "default", "CREATE (:Lock {id: 2})")
    second = threading.Thread(target=lambda: db.resp().execute_command(*write))
    try:
        holder.execute_command("GRAPH.QUERY", "default", "CREATE (:Lock {id: 1})")
        # A second write cannot make progress while the transaction is open.
        second.start()
        second.join(2)
        assert second.is_alive(), "the second writer was not blocked"
    finally:
        holder.execute_command("GRAPH.COMMIT")
    second.join(30)
    assert db.rows("MATCH (n:Lock) RETURN count(n)") == [[2]]


@probe
def bulk_import():
    query = "LOAD CSV WITH HEADERS FROM 'people.csv' AS row CREATE (:Csv {name: row.name})"
    db.rows(query)
    assert db.rows("MATCH (n:Csv) RETURN n.name ORDER BY n.name") == [["Ada"], ["Bo"]]


@probe
def export():
    db.rows("CREATE (:Out {name: 'Malmö'})-[:OUT_TO]->(:Out)")
    snapshot = db.request("/api/snapshot/export", {}, raw=True)
    lines = [json.loads(line) for line in gzip.decompress(snapshot).decode().splitlines()]
    text = json.dumps(lines, ensure_ascii=False)
    assert "Malmö" in text and "OUT_TO" in text


@probe
def change_stream():
    last = db.request("/api/cdc/events?after=0&limit=1")["latest"]
    db.rows("CREATE (:Feed {id: 7})")
    [event] = db.request(f"/api/cdc/events?after={last}")["events"]
    assert event["op"] == "node_created" and event["properties"] == {"id": 7}


@probe
def slow_query_log():
    slow = "UNWIND range(1, 2000000) AS i WITH i WHERE i % 7 = 0 RETURN sum(i)"
    db.rows(slow)
    db.rows("RETURN 1")
    logged = [entry["query"] for entry in db.request("/api/slowlog")["entries"]]
    assert slow in logged and "RETURN 1" not in logged


@probe
def metrics():
    text = db.request("/metrics", raw=True).decode()
    assert "# TYPE samyama_nodes gauge" in text


@probe
def http_api():
    assert db.rows("RETURN 42 AS n") == [[42]]


@probe
def server():
    client = db.resp()
    assert client.execute_command("GRAPH.QUERY", "default", "RETURN 42 AS n") == [["n"], [42]]


@probe
def container_image():
    assert db.request("/api/status")["version"] == VERSION  # every probe runs in the image


@probe
def bolt():
    # Neither published port answers the Bolt handshake with a protocol version.
    greeting = bytes.fromhex("6060b017") + bytes([0, 0, 4, 4]) + bytes(12)
    for port in (6379, 8080):
        with socket.create_connection(("127.0.0.1", published(db.name, port)), 5) as client:
            client.sendall(greeting)
            client.settimeout(3)
            try:
                answer = client.recv(4)
            except (TimeoutError, ConnectionError):
                answer = b""
        assert answer[:3] != bytes([0, 0, 4]), "Bolt answered: update the entry"


def data_files(running: Server) -> list[str]:
    """What the server has written to its data folder."""
    copy = Path(tempfile.mkdtemp(dir=folder)) / "data"
    command = ["docker", "cp", f"{running.name}:/data", str(copy)]
    subprocess.run(command, check=True, capture_output=True)
    return [str(path.relative_to(copy)) for path in copy.rglob("*") if path.is_file()]


@probe
def on_disk():
    with samyama() as running:
        running.rows("CREATE (:Kept {id: 1})")
        assert any(name.endswith("CURRENT") for name in data_files(running))  # a RocksDB
        restart = ["docker", "restart", "-t", "5", running.name]
        subprocess.run(restart, check=True, capture_output=True)
        wait_until(lambda: running.rows("MATCH (n:Kept) RETURN n.id") == [[1]], 60)


@probe
def in_memory():
    with samyama("--ephemeral") as running:
        running.rows("CREATE (:N)")
        assert not any(name.endswith("CURRENT") for name in data_files(running))


CREDENTIALS = {
    "reader": ("r" * 64, "read"),
    "writer": ("w" * 64, "write"),
    "admin": ("a" * 64, "admin"),
}


@contextmanager
def secured():
    lines = [
        f"{name}:{hashlib.sha256(token.encode()).hexdigest()}:roles={role}\n"
        for name, (token, role) in CREDENTIALS.items()
    ]
    (folder / "auth").write_text("".join(lines))
    (folder / "auth").chmod(0o644)
    (folder / "grant-key").write_text(os.urandom(32).hex())
    (folder / "grant-key").chmod(0o644)
    mount = ("-v", f"{folder / 'auth'}:/auth:ro", "-v", f"{folder / 'grant-key'}:/grant-key:ro")
    flags = ("--auth-file", "/auth", "--audit-log", "/data/audit.log", "--grant-key", "/grant-key")
    with samyama(*flags, options=mount) as running:
        reader = Server(running.name, token=CREDENTIALS["reader"][0])
        writer = Server(running.name, token=CREDENTIALS["writer"][0])
        yield running, reader, writer


@probe
def authentication():
    with secured() as (anonymous, reader, _):
        refused(lambda: anonymous.rows("RETURN 1"), "401")
        assert reader.rows("RETURN 1") == [[1]]
        refused(lambda: anonymous.resp().execute_command("GRAPH.LIST"), "authentication required")


@probe
def role_based_access():
    with secured() as (running, reader, writer):
        writer.rows("CREATE (:Secret), (:Public)")
        refused(lambda: reader.rows("CREATE (:N)"), "403")
        # An administrator can issue a token for some operations on some labels.
        admin = Server(running.name, token=CREDENTIALS["admin"][0])
        limits = {
            "exp": int(time.time()) + 600,
            "tenants": ["default"],
            "ops": ["read"],
            "allow_labels": ["Public"],
        }
        limited = Server(running.name, token=admin.request("/api/auth/grants", limits)["token"])
        assert limited.rows("MATCH (n:Public) RETURN count(n)") == [[1]]
        refused(lambda: limited.rows("MATCH (n:Secret) RETURN count(n)"), "403")
        refused(lambda: limited.rows("MATCH (n) RETURN count(n)"), "403")
        refused(lambda: limited.rows("CREATE (:Public)"), "403")
        # Only an administrator can.
        refused(lambda: writer.request("/api/auth/grants", limits), "403")


@probe
def audit_log():
    with secured() as (running, _, writer):
        writer.rows("CREATE (:Audited)")
        copy = folder / "audit.log"
        source = f"{running.name}:/data/audit.log"
        subprocess.run(["docker", "cp", source, str(copy)], check=True, capture_output=True)
        records = [json.loads(line) for line in copy.read_text().splitlines()]
        assert any("writer" in json.dumps(r) and "/api/query" in json.dumps(r) for r in records)


@probe
def encryption_in_transit():
    key, certificate = folder / "tls.key", folder / "tls.crt"
    command = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1"]
    command += ["-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1"]
    command += ["-addext", "basicConstraints=critical,CA:FALSE"]
    command += ["-keyout", str(key), "-out", str(certificate)]
    subprocess.run(command, check=True, capture_output=True)
    key.chmod(0o644)
    mounts = ("-v", f"{certificate}:/tls.crt:ro", "-v", f"{key}:/tls.key:ro")
    flags = ("--tls-cert", "/tls.crt", "--tls-key", "/tls.key")
    trust = ssl.create_default_context(cafile=str(certificate))
    with samyama(*flags, options=mounts, scheme="https", tls=trust) as running:
        assert running.rows("RETURN 1") == [[1]]
        # A client without TLS gets no HTTP answer.
        try:
            Server(running.name).rows("RETURN 1")
            raise AssertionError("plain HTTP was answered")
        except (http.client.BadStatusLine, ConnectionError):
            pass
        # The Redis protocol port stays in plain text.
        assert running.resp().ping()
        secure = running.resp(ssl=True, ssl_cert_reqs="none", socket_connect_timeout=5)
        refused(secure.ping, "timeout")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary)
        (folder / "import").mkdir()
        (folder / "import" / "people.csv").write_text("name\nAda\nBo\n")
        folder.chmod(0o755)
        mount = ("-v", f"{folder / 'import'}:/import:ro", "-e", "SLOW_QUERY_MS=200")
        with samyama("--import-dir", "/import", "--cdc-retention", "100000", options=mount) as db:
            main("Samyama", VERSION)
