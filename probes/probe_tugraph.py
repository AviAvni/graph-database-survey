# /// script
# requires-python = ">=3.12"
# dependencies = ["neo4j==5.28.2"]
# ///
"""Confirms TuGraph features by running them. Needs Docker: uv run probes/probe_tugraph.py
The image is amd64 only."""

import base64
import itertools
import json
import ssl
import subprocess
import tempfile
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from common import container, download, main, probe, refused, wait_until
from neo4j import GraphDatabase

VERSION = "4.5.2"
IMAGE = (
    f"tugraph/tugraph-runtime-centos7:{VERSION}"
    "@sha256:b1b0ecc39a580a7cbdac7b4b7ce35f6a92f0981254d314bc1c0a50ca71d4df0d"
)
PASSWORD = "73@TuGraph"  # the image's published first password
SERVER = ("lgraph_server", "-d", "run")
names = (f"p{i}" for i in itertools.count())


def docker(*arguments: str) -> str:
    command = ["docker", *arguments]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


def mapped(name: str, port: int) -> int:
    return int(docker("port", name, str(port)).split()[0].rsplit(":", 1)[1])


class Server:
    def __init__(self, name: str, port: int, scheme: str = "http"):
        self.name, self.port, self.scheme = name, port, scheme
        self.tokens: dict[str, str] = {}

    def post(self, path: str, body: dict, token: str = "") -> dict:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        url = f"{self.scheme}://127.0.0.1:{self.port}{path}"
        request = urllib.request.Request(url, json.dumps(body).encode(), headers)
        # The certificate used for HTTPS is made for this run.
        context = None
        if self.scheme == "https":
            context = ssl._create_unverified_context()
            # The server picks a suite without forward secrecy, which Python leaves out.
            context.set_ciphers("AES256-GCM-SHA384")
        try:
            with urllib.request.urlopen(request, timeout=60, context=context) as reply:
                return json.loads(reply.read())
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"{error.code} {error.read().decode()}") from None

    def login(self, user: str = "admin", password: str = PASSWORD) -> str:
        return self.post("/login", {"user": user, "password": password})["jwt"]

    def query(self, script: str, user: str = "admin", password: str = PASSWORD, path="/cypher"):
        if user not in self.tokens:
            self.tokens[user] = self.login(user, password)
        body = {"graph": "default", "script": script}
        return self.post(path, body, self.tokens[user])["result"]

    def shell(self, script: str) -> str:
        return docker("exec", self.name, "sh", "-c", script)


db: Server
bolt_port: int


@contextmanager
def server_with(*arguments: str, options: tuple[str, ...] = (), scheme: str = "http"):
    options = ("--platform", "linux/amd64", "-p", "127.0.0.1::7687", *options)
    with container(IMAGE, 7070, *options, command=(*SERVER, *arguments)) as (name, port):
        server = Server(name, port, scheme)
        wait_until(lambda: server.login() != "", 120)
        yield server


def label(*fields: str, server: Server | None = None) -> str:
    """A new vertex label with an integer primary key `id` and the given optional fields."""
    name = next(names)
    extra = "".join(f", '{f.split(':')[0]}', '{f.split(':')[1]}', true" for f in fields)
    (server or db).query(f"CALL db.createVertexLabel('{name}', 'id', 'id', 'INT32', false{extra})")
    return name


def edge_label(start: str, end: str, *fields: str) -> str:
    name = next(names)
    extra = "".join(f", '{f.split(':')[0]}', '{f.split(':')[1]}', true" for f in fields)
    db.query(f"CALL db.createEdgeLabel('{name}', '[[\"{start}\",\"{end}\"]]'{extra})")
    return name


def vertices(node: str, ids: range) -> None:
    """Creates them in one comma-separated CREATE. (UNWIND ... CREATE makes only the first.)"""
    db.query("CREATE " + ", ".join(f"(:{node} {{id: {i}}})" for i in ids))


def chain() -> tuple[str, str]:
    """Five vertices in a line, with ids 1 to 5."""
    node = label()
    step = edge_label(node, node)
    vertices(node, range(1, 6))
    for i in range(1, 5):
        db.query(
            f"MATCH (a:{node} {{id: {i}}}), (b:{node} {{id: {i + 1}}}) CREATE (a)-[:{step}]->(b)"
        )
    return node, step


def count(node: str) -> int:
    return db.query(f"MATCH (n:{node}) RETURN count(n)")[0][0]


@probe
def property_graph():
    a = label("x:INT32")
    r = edge_label(a, a, "y:INT32")
    db.query(f"CREATE (:{a} {{id: 1, x: 10}})-[:{r} {{y: 2}}]->(:{a} {{id: 2}})")
    assert db.query(f"MATCH (n:{a})-[r:{r}]->(m) RETURN n.x, r.y, m.id") == [[10, 2, 2]]


@probe
def typed_schema():
    a = label("x:INT32")
    refused(lambda: db.query(f"CREATE (:{a} {{id: 1, x: 'text'}})"), "cannot convert")
    refused(lambda: db.query(f"CREATE (:{a} {{id: 2, undeclared: 1}})"), "undeclared")


@probe
def constraints():
    a, b = label(), label()
    r = edge_label(a, a)
    db.query(f"CREATE (:{a} {{id: 1}}), (:{b} {{id: 1}})")
    refused(lambda: db.query(f"CREATE (:{a} {{id: 1}})"), "index value already exists")
    refused(lambda: db.query(f"CREATE (:{a})"), "not optional")
    query = f"MATCH (x:{a} {{id: 1}}), (y:{b} {{id: 1}}) CREATE (x)-[:{r}]->(y)"
    refused(lambda: db.query(query), "constraint")


@probe
def nested_values():
    a = label("v:FLOAT_VECTOR")
    db.query(f"CREATE (:{a} {{id: 1, v: [1.5, 2.0]}})")
    assert "1.5" in str(db.query(f"MATCH (n:{a}) RETURN n.v"))
    for kind in ("LIST", "MAP"):
        refused(lambda kind=kind: label(f"x:{kind}"), "unknown type name")


@probe
def temporal_spatial():
    a = label("d:DATE", "t:DATETIME", "p:POINT")
    db.query(f"CREATE (:{a} {{id: 1, d: '2026-12-27', t: '2026-12-27 10:30:00'}})")
    query = f"MATCH (n:{a}) WHERE n.d < date('2027-01-01') RETURN n.d, n.t"
    assert db.query(query) == [["2026-12-27", "2026-12-27 10:30:00"]]
    refused(lambda: db.query(f"CREATE (:{a} {{id: 2, d: 'not a date'}})"), "date")


@probe
def opencypher():
    a = label()
    vertices(a, range(1, 5))
    db.query(f"MERGE (:{a} {{id: 1}})")
    db.query(f"MATCH (n:{a} {{id: 4}}) DELETE n")
    query = f"MATCH (n:{a}) WITH n ORDER BY n.id DESC RETURN collect(n.id), sum(n.id)"
    assert db.query(query) == [["[3,2,1]", 6]]


@probe
def gql():
    node, step = chain()
    query = f"MATCH (a:{node})-[:{step}]->(b) WHERE a.id = 1 RETURN b.id"
    assert db.query(query, path="/gql") == [[2]]
    # Only part of the standard: transactions cannot be started.
    refused(lambda: db.query("START TRANSACTION", path="/gql"), "gqlexception")


@probe
def variable_length_paths():
    node, step = chain()
    query = f"MATCH (:{node} {{id: 1}})-[:{step}*1..3]->(b) RETURN b.id ORDER BY b.id"
    assert db.query(query) == [[2], [3], [4]]


@probe
def shortest_paths():
    a = label()
    r = edge_label(a, a, "km:DOUBLE")
    vertices(a, range(1, 4))
    # The direct road is longer than the detour.
    for start, end, km in ((1, 2, 10), (1, 3, 1), (3, 2, 1)):
        db.query(
            f"MATCH (x:{a} {{id: {start}}}), (y:{a} {{id: {end}}})"
            f" CREATE (x)-[:{r} {{km: {km}.0}}]->(y)"
        )
    ends = f"MATCH (x:{a} {{id: 1}}), (y:{a} {{id: 2}}) CALL algo.shortestPath(x, y"
    returned = " YIELD nodeCount, totalCost RETURN nodeCount, totalCost"
    # Every edge costs 1, also when a weight property is named.
    for config in ("", ", {weightProperty: 'km'}"):
        assert db.query(f"{ends}{config}){returned}") == [[2, 1]], config


def vectors() -> str:
    a = label("v:FLOAT_VECTOR")
    db.query(f"CALL db.addVertexVectorIndex('{a}', 'v', {{dimension: 2}})")
    db.query(f"CREATE (:{a} {{id: 1, v: [1.0, 0.0]}}), (:{a} {{id: 2, v: [0.0, 9.0]}})")
    return a


@probe
def full_text_index():
    # The published server is built without it: the option is unknown, and it stays switched off.
    done = subprocess.run(
        ["docker", "exec", db.name, "lgraph_server", "--enable_fulltext_index", "true"],
        capture_output=True,
        text=True,
    )
    assert "enable_fulltext_index cannot be recognized" in done.stdout + done.stderr, done
    assert ["enable_fulltext_index", False] in db.query("CALL dbms.config.list()")
    a = label("t:STRING")
    add = f"CALL db.addFullTextIndex(true, '{a}', 't')"
    refused(lambda: db.query(add), "fulltext index is not enabled")


@probe
def vector_index():
    a = vectors()
    assert [a, "v", "hnsw"] in [r[:3] for r in db.query("CALL db.showVertexVectorIndex()")]
    nearest = f"CALL db.vertexVectorKnnSearch('{a}', 'v', [1.0, 0.1], {{top_k: 1}}) YIELD node"
    assert db.query(f"{nearest} RETURN node.id") == [[1]]


@probe
def graph_vector_queries():
    a = vectors()
    x = label("name:STRING")
    r = edge_label(a, x)
    db.query(f"CREATE (:{x} {{id: 1, name: 'near'}})")
    db.query(f"MATCH (d:{a} {{id: 1}}), (y:{x} {{id: 1}}) CREATE (d)-[:{r}]->(y)")
    query = (
        f"CALL db.vertexVectorKnnSearch('{a}', 'v', [1.0, 0.1], {{top_k: 1}}) YIELD node"
        f" MATCH (node)-[:{r}]->(y) RETURN y.name"
    )
    assert db.query(query) == [["near"]]


@probe
def property_indexes():
    a = label("n:INT32")
    for i in range(20):
        db.query(f"CREATE (:{a} {{id: {i}, n: {i}}})")
    listed = f"CALL db.indexes() YIELD label, field WITH label, field WHERE label = '{a}'"
    assert db.query(f"{listed} RETURN field") == [["id"]]
    db.query(f"CALL db.addIndex('{a}', 'n', true)")
    assert sorted(db.query(f"{listed} RETURN field")) == [["id"], ["n"]]
    query = f"MATCH (x:{a}) WHERE x.n = 7 RETURN x.id"
    assert "Node Index Seek" in str(db.query("EXPLAIN " + query))
    assert db.query(query) == [[7]]
    assert db.query(f"MATCH (x:{a}) WHERE x.n > 15 RETURN count(x)") == [[4]]
    # The index is really there: it was asked to keep values unique, and it does.
    refused(lambda: db.query(f"CREATE (:{a} {{id: 100, n: 7}})"), "already exists")


@probe
def query_plans():
    node, step = chain()
    query = f"MATCH (a:{node} {{id: 1}})-[:{step}]->(b) RETURN b"
    assert "Execution Plan" in str(db.query("EXPLAIN " + query))
    assert "Pattern Graph" in str(db.query("PROFILE " + query))


def driver(user: str = "admin", password: str = PASSWORD, scheme: str = "bolt", port: int = 0):
    url = f"{scheme}://127.0.0.1:{port or bolt_port}"
    return GraphDatabase.driver(url, auth=(user, password))


@probe
def bolt():
    with driver() as client, client.session(database="default") as session:
        assert session.run("RETURN 40 + 2 AS n").single()["n"] == 42


@probe
def acid():
    a = label()
    db.query(f"CREATE (:{a} {{id: 1}})")
    # One query is undone as a whole.
    query = f"CREATE (:{a} {{id: 2}}), (:{a} {{id: 1}})"
    refused(lambda: db.query(query), "already exists")
    assert count(a) == 1
    # Queries cannot be grouped, and commits are not flushed to disk by default.
    with driver() as client, client.session(database="default") as session:
        refused(
            lambda: session.begin_transaction().run("RETURN 1").consume(),
            "explicit transactions are not currently supported",
        )
    with server_with() as fresh:
        assert ["durable", False] in fresh.query("CALL dbms.config.list()")


@probe
def durability_settings():
    with server_with() as server:
        for value in (True, False):
            server.query(f"CALL dbms.config.update({{durable: {str(value).lower()}}})")
            server.tokens.clear()  # changing the settings signs everyone out
            assert ["durable", value] in server.query("CALL dbms.config.list()")


@probe
def server():
    assert ["lgraph_version", VERSION] in db.query("CALL dbms.system.info()")


@probe
def container_image():
    assert db.query("RETURN 1") == [[1]]  # every probe here runs in the published image


@probe
def http_api():
    assert db.query("RETURN 40 + 2") == [[42]]


@probe
def authentication():
    refused(lambda: db.post("/cypher", {"graph": "default", "script": "RETURN 1"}), "no token")
    refused(lambda: db.login("admin", "wrong-password"), "bad user/password")
    refused(lambda: driver(password="wrong-password").verify_connectivity(), "auth")


@probe
def role_based_access():
    a = label()
    db.query(f"CREATE (:{a} {{id: 1}})")
    db.query("CALL dbms.security.createRole('reader', 'reads')")
    db.query("CALL dbms.security.modRoleAccessLevel('reader', {default: 'READ'})")
    db.query("CALL dbms.security.createUser('bob', 'bobpassword1')")
    db.query("CALL dbms.security.addUserRoles('bob', ['reader'])")
    assert db.query(f"MATCH (n:{a}) RETURN count(n)", "bob", "bobpassword1") == [[1]]
    refused(
        lambda: db.query(f"CREATE (:{a} {{id: 2}})", "bob", "bobpassword1"),
        "no write permission",
    )


@probe
def audit_log():
    db.query("RETURN 'find-me-in-the-audit-log'")
    wait_until(
        lambda: "find-me-in-the-audit-log" in db.shell("cat /var/lib/lgraph/data/_audit_log_/*.log")
    )


@probe
def command_line():
    ask = "echo 'RETURN 6 * 7 AS answer;' | lgraph_cli --port 7687 --format json"
    assert "42" in db.shell(ask)


def export_of(directory: str, kind: str = "json") -> str:
    """Exports a database folder inside the container and gives the exported data."""
    out = f"/tmp/{next(names)}"
    db.shell(f"lgraph_export -d {directory} -e {out} -u admin -p {PASSWORD} -f {kind}")
    return db.shell(f"cat {out}/*")


@probe
def export():
    a = label("name:STRING")
    db.query(f"CREATE (:{a} {{id: 1, name: 'exported-name'}})")
    for kind in ("json", "csv"):
        assert "exported-name" in export_of("/var/lib/lgraph/data", kind), kind


@probe
def bulk_import():
    config = {
        "schema": [
            {
                "label": "city",
                "type": "VERTEX",
                "primary": "name",
                "properties": [{"name": "name", "type": "STRING"}],
            }
        ],
        "files": [{"path": "/tmp/in.csv", "format": "CSV", "label": "city", "columns": ["name"]}],
    }
    encoded = base64.b64encode(json.dumps(config).encode()).decode()
    db.shell(f"echo {encoded} | base64 -d > /tmp/in.json; printf 'Haifa\\nAcre\\n' > /tmp/in.csv")
    db.shell("lgraph_import -c /tmp/in.json -d /tmp/imported --overwrite 1")
    text = export_of("/tmp/imported")
    assert "Haifa" in text and "Acre" in text, text


@probe
def online_backup():
    a, stop, written = label(), threading.Event(), [0]

    def write():
        while not stop.is_set():
            db.query(f"CREATE (:{a} {{id: {written[0]}}})")
            written[0] += 1

    writer = threading.Thread(target=write)
    writer.start()
    try:
        wait_until(lambda: written[0] > 20)
        before = written[0]
        db.shell("lgraph_backup -s /var/lib/lgraph/data -d /tmp/backup")
        wait_until(lambda: written[0] > before)
    finally:
        stop.set()
        writer.join()
    saved = export_of("/tmp/backup").count("\n")
    assert saved >= before, (saved, before)


@probe
def on_disk():
    with server_with() as server:
        a = label(server=server)
        server.query(f"CREATE (:{a} {{id: 7}})")
        docker("restart", server.name)
        again = Server(server.name, mapped(server.name, 7070))
        wait_until(lambda: again.login() != "", 120)
        assert again.query(f"MATCH (n:{a}) RETURN n.id") == [[7]]


# CentOS 7 packages with the Python 3.6 that the embedded module was built for.
CENTOS = "https://vault.centos.org/7.9.2009"
PACKAGES = (
    (
        "os/x86_64/Packages/blas-3.4.2-8.el7.x86_64.rpm",
        "dfa01d01bfd0895b9f813a7e66fe8bc52421c703dcba303121dafe62d89d7140",
    ),
    (
        "os/x86_64/Packages/lapack-3.4.2-8.el7.x86_64.rpm",
        "979792b8461df47e65b9ad99dee0f2461c9011ab57095414d087fae9cdbc5dfa",
    ),
    (
        "os/x86_64/Packages/libgfortran-4.8.5-44.el7.x86_64.rpm",
        "fcb704ac8a8c78ac003a7cc630918237ed74b1e02832ab79f127da2a551d96ae",
    ),
    (
        "updates/x86_64/Packages/python3-3.6.8-21.el7_9.x86_64.rpm",
        "40e97878099ade8002e5833f16600e777791b1a319a702abc746d9b4194aa4da",
    ),
    (
        "updates/x86_64/Packages/python3-libs-3.6.8-21.el7_9.x86_64.rpm",
        "c0f34781687d2456cffd35d278bdf12469af28f83cafc51ead4a756ded452bdd",
    ),
)


@probe
def embedded():
    with server_with() as server:
        node = label(server=server)
        server.query(f"CREATE (:{node} {{id: 1}}), (:{node} {{id: 2}}), (:{node} {{id: 3}})")
        server.shell("mkdir -p /tmp/rpms")
        for path, sha256 in PACKAGES:
            package = download(f"{CENTOS}/{path}", sha256)
            docker("cp", str(package), f"{server.name}:/tmp/rpms/")
        server.shell("rpm -i --nodeps /tmp/rpms/*.rpm")
        server.shell("lgraph_backup -s /var/lib/lgraph/data -d /tmp/copy")
        # A Python process opens the database itself: no server is asked.
        program = (
            "import os, lgraph_db_python as lgraph\n"
            "galaxy = lgraph.PyGalaxy('/tmp/copy')\n"
            f"galaxy.SetCurrentUser('admin', '{PASSWORD}')\n"
            "txn = galaxy.OpenGraph('default', True).CreateReadTxn()\n"
            "print('vertices', txn.GetNumVertices(), flush=True)\n"
            "os._exit(0)\n"
        )
        environment = (
            "-e", "PYTHONPATH=/usr/local/lib64/lgraph",
            "-e", "LD_PRELOAD=/usr/lib64/liblapack.so.3",
        )  # fmt: skip
        found = docker("exec", *environment, server.name, "python3", "-c", program)
        assert "vertices 3" in found, found


@probe
def encryption_in_transit():
    folder = Path(tempfile.mkdtemp())
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", "/CN=127.0.0.1", "-keyout", folder / "key.pem", "-out", folder / "cert.pem"],
        check=True, capture_output=True,
    )  # fmt: skip
    for path in folder.iterdir():
        path.chmod(0o644)
    options = ("-v", f"{folder}:/certs:ro")
    arguments = (
        "--ssl_auth", "true", "--server_key", "/certs/key.pem", "--server_cert", "/certs/cert.pem",
    )  # fmt: skip
    with server_with(*arguments, options=options, scheme="https") as secure:
        assert secure.query("RETURN 1") == [[1]]
        refused(
            lambda: Server(secure.name, secure.port).login(), "closed connection without response"
        )
        # Bolt on the same server stays unencrypted.
        port = mapped(secure.name, 7687)
        with driver(port=port) as plain:
            plain.verify_connectivity()
        with driver(scheme="bolt+ssc", port=port) as encrypted:
            refused(encrypted.verify_connectivity, "Failed to establish encrypted connection")


if __name__ == "__main__":
    with server_with("--enable_audit_log", "true") as db:
        bolt_port = mapped(db.name, 7687)
        main("TuGraph", VERSION)
