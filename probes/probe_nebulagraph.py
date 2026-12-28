# /// script
# requires-python = ">=3.12"
# dependencies = ["nebula3-python==3.8.3"]
# ///
"""Confirms NebulaGraph features by running them. Needs Docker: uv run probes/probe_nebulagraph.py
The database is three services, run on a network that the probe creates and removes."""

import itertools
import json
import os
import socket
import ssl
import subprocess
import tempfile
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from common import container, main, probe, refused, wait_until
from nebula3.Config import Config, SSL_config
from nebula3.gclient.net import ConnectionPool

VERSION = "3.8.0"
DIGESTS = {
    "metad": "ab687bd32d3e441d436842b41427ba0961a5e169c46997ef03fa4dcfd5388b35",
    "storaged": "7142642ee69001a5b5c50520196538d58bb2ec3930707c067cb4c4e2be3890f9",
    "graphd": "1040573cc684ea6cc5e673b667422e9abab607c9d553c2c17c7bac6ad8a74e05",
    "console": "7428b5a914f4117a98c3c4b6c55cc846739154b5c6450bbf09116a65fd00d619",
}
# The released importer that works with this server. It has its own version numbers.
IMPORTER = (
    "vesoft/nebula-importer:v4.1.0"
    "@sha256:088e152808e4c8982c03e08f5c46c468a4aab8e080542da3a62ac1f8493d81a6"
)
FLAGS = (
    "--meta_server_addrs=metad0:9559",
    "--heartbeat_interval_secs=1",
    # A busy machine should not stop a throwaway server.
    "--system_memory_high_watermark_ratio=1.0",
)
NETWORK = f"probe-nebula-{os.getpid()}"
names = (f"n{i}" for i in itertools.count())


def image(service: str) -> str:
    return f"vesoft/nebula-{service}:v{VERSION}@sha256:{DIGESTS[service]}"


def docker(*arguments: str) -> str:
    command = ["docker", *arguments]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


def mapped(name: str, port: int) -> int:
    return int(docker("port", name, str(port)).split()[0].rsplit(":", 1)[1])


@contextmanager
def service(kind: str, alias: str, port: int, *flags: str, options: tuple[str, ...] = ()):
    network = ("--network", NETWORK, "--network-alias", alias, "--memory", "1g")
    command = (*FLAGS, f"--local_ip={alias}", *flags)
    if kind != "graphd":
        # Nor should a full disk. The graph service has no such flag.
        command = (*command, "--minimum_reserved_bytes=0")
    with container(image(kind), port, *network, *options, command=command) as found:
        yield found


class Client:
    """A session with one graph service. A statement that fails raises its error."""

    def __init__(self, port: int, user: str = "root", password: str = "nebula", tls=None):
        self.pool = ConnectionPool()
        assert self.pool.init([("127.0.0.1", port)], Config(), tls)
        self.session = self.pool.get_session(user, password)

    def __call__(self, statement: str) -> list:
        result = self.session.execute(statement)
        if not result.is_succeeded():
            raise RuntimeError(result.error_msg())
        return [[v.cast() for v in result.row_values(i)] for i in range(result.row_size())]

    def plan(self, statement: str) -> str:
        result = self.session.execute(statement)
        assert result.is_succeeded(), result.error_msg()
        return str(result.plan_desc())


def connect(port: int, **options) -> Client:
    wait_until(lambda: Client(port, **options), 120)
    return Client(port, **options)


db: Client
graph_port: int
containers: dict[str, str] = {}
ports: dict[str, int] = {}


def space(client: Client | None = None) -> str:
    """A new, empty graph space, chosen for the statements that follow."""
    client, name = client or db, next(names)
    create = f"CREATE SPACE {name}(partition_num=1, replica_factor=1, vid_type=FIXED_STRING(32))"
    # For a moment after a late heartbeat, the meta service says there is no storage host.
    wait_until(lambda: client(create) == [], 60)
    wait_until(lambda: client(f"USE {name}") == [], 60)
    return name


def schema(*statements: str) -> None:
    """Changes the schema and waits until all services have heard of it."""
    for statement in statements:
        wait_until(lambda statement=statement: db(statement) == [], 60)


def settled(statement: str) -> None:
    """Runs a write that needs a schema the storage service may not have heard of yet."""
    wait_until(lambda: db(statement) == [], 60)


def chain() -> None:
    """A new space with four vertices in a line: a, b, c, d."""
    space()
    schema("CREATE TAG v(name string)", "CREATE EDGE e()")
    settled('INSERT VERTEX v(name) VALUES "a":("a"), "b":("b"), "c":("c"), "d":("d")')
    settled('INSERT EDGE e() VALUES "a"->"b":(), "b"->"c":(), "c"->"d":()')


@probe
def property_graph():
    space()
    schema("CREATE TAG p(x int)", "CREATE EDGE k(y int)")
    settled('INSERT VERTEX p(x) VALUES "a":(1), "b":(2)')
    settled('INSERT EDGE k(y) VALUES "a"->"b":(3)')
    query = 'MATCH (a:p)-[r:k]->(b:p) WHERE id(a) == "a" RETURN a.p.x, r.y, b.p.x'
    assert db(query) == [[1, 3, 2]]


@probe
def typed_schema():
    space()
    schema("CREATE TAG p(age int)")
    settled('INSERT VERTEX p(age) VALUES "a":(1)')
    refused(lambda: db('INSERT VERTEX p(age) VALUES "b":("old")'), "data type does not meet")
    refused(lambda: db('INSERT VERTEX p(other) VALUES "c":(1)'), "unknown column")


@probe
def constraints():
    space()
    schema("CREATE TAG p(name string NOT NULL, age int)")
    settled('INSERT VERTEX p(name, age) VALUES "a":("same", 1)')
    refused(lambda: db('INSERT VERTEX p(age) VALUES "b":(2)'), "not null")
    # There is no uniqueness rule to declare, and repeated values are accepted.
    refused(lambda: db("CREATE UNIQUE TAG INDEX u ON p(name(32))"), "syntaxerror")
    db('INSERT VERTEX p(name, age) VALUES "c":("same", 3)')
    assert db('FETCH PROP ON p "a", "c" YIELD p.name') == [["same"], ["same"]]


@probe
def nested_values():
    space()
    for kind in ("list", "map"):
        refused(lambda kind=kind: db(f"CREATE TAG t(a {kind})"), "syntaxerror")
    schema("CREATE TAG p(a string)")
    settled('INSERT VERTEX p(a) VALUES "a":("x")')
    for value in ("[1, 2]", "{k: 1}"):
        statement = f'INSERT VERTEX p(a) VALUES "b":({value})'
        refused(lambda statement=statement: db(statement), "error")
    assert db('FETCH PROP ON p "b" YIELD p.a') == []


@probe
def temporal_spatial():
    space()
    schema("CREATE TAG t(d date, at geography(point))")
    settled('INSERT VERTEX t(d, at) VALUES "a":(date("2026-12-27"), ST_Point(34, 32))')
    query = 'FETCH PROP ON t "a" YIELD t.d.year, ST_Distance(t.at, ST_Point(34, 33))'
    year, meters = db(query)[0]
    assert year == 2026 and 110_000 < meters < 112_500, meters


@probe
def opencypher():
    chain()
    query = 'MATCH (a)-[:e]->(b) WHERE id(a) == "a" WITH b RETURN count(b), collect(b.v.name)'
    assert len(db(query)) == 1 and db(query)[0][0] == 1
    # Only part of the reading syntax: openCypher writes are not in the grammar.
    for write in ('CREATE (:v {name: "x"})', 'MERGE (:v {name: "x"})'):
        refused(lambda write=write: db(write), "syntaxerror")


@probe
def gql():
    chain()
    # A GQL quantified path pattern is not understood by the open-source edition.
    query = 'MATCH (a)-[:e]->{1,3}(b) WHERE id(a) == "a" RETURN id(b)'
    refused(lambda: db(query), "syntaxerror")


@probe
def variable_length_paths():
    chain()
    query = 'MATCH (a)-[:e*1..3]->(b) WHERE id(a) == "a" RETURN id(b) AS i ORDER BY i'
    assert db(query) == [["b"], ["c"], ["d"]]
    query = 'GO 2 TO 3 STEPS FROM "a" OVER e YIELD dst(edge) AS i | ORDER BY $-.i'
    assert db(query) == [["c"], ["d"]]


@probe
def shortest_paths():
    space()
    schema("CREATE TAG v()", "CREATE EDGE road(km int)")
    settled('INSERT VERTEX v() VALUES "a":(), "b":(), "c":()')
    # The direct road is longer than the detour.
    settled('INSERT EDGE road(km) VALUES "a"->"b":(10), "a"->"c":(1), "c"->"b":(1)')
    find = 'FIND SHORTEST PATH FROM "a" TO "b" OVER road'
    assert db(f"{find} YIELD path AS p | YIELD length($-.p)") == [[1]]
    refused(lambda: db(f"{find} WEIGHT km YIELD path AS p"), "syntaxerror")


@probe
def property_indexes():
    space()
    schema("CREATE TAG p(n int)")
    settled("INSERT VERTEX p(n) VALUES " + ", ".join(f'"v{i}":({i})' for i in range(20)))
    query = "LOOKUP ON p WHERE p.n > 15 YIELD p.n AS n | ORDER BY $-.n"
    refused(lambda: db(query), "no index to use")
    schema("CREATE TAG INDEX by_n ON p(n)")
    wait_until(lambda: db("REBUILD TAG INDEX by_n") != [], 60)
    wait_until(lambda: db(query) == [[16], [17], [18], [19]], 60)


@probe
def query_plans():
    chain()
    statement = 'GO FROM "a" OVER e YIELD dst(edge)'
    for word in ("EXPLAIN", "PROFILE"):
        plan = db.plan(f"{word} {statement}")
        assert "ExpandAll" in plan or "GetNeighbors" in plan, plan


@probe
def acid():
    space()
    schema("CREATE TAG p(age int)")
    settled('INSERT VERTEX p(age) VALUES "a":(1)')
    # There are no transactions: what ran before a failing statement stays.
    refused(lambda: db("BEGIN"), "syntaxerror")
    two = 'INSERT VERTEX p(age) VALUES "b":(2); INSERT VERTEX p(age) VALUES "c":("x")'
    refused(lambda: db(two), "data type does not meet")
    assert db('FETCH PROP ON p "b", "c" YIELD p.age') == [[2]]


def flags(kind: str, **changes) -> str:
    url = f"http://127.0.0.1:{ports[kind]}/flags"
    if changes:
        body = json.dumps(changes).encode()
        request = urllib.request.Request(url, body, method="PUT")
        request.add_header("Content-Type", "application/json")
        urllib.request.urlopen(request, timeout=20).read()
    with urllib.request.urlopen(url, timeout=20) as reply:
        return reply.read().decode()


@probe
def durability_settings():
    assert "rocksdb_wal_sync=0" in flags("storaged")
    try:
        assert "rocksdb_wal_sync=1" in flags("storaged", rocksdb_wal_sync=True)
    finally:
        flags("storaged", rocksdb_wal_sync=False)


@probe
def server():
    assert db("SHOW HOSTS GRAPH")[0][-1] == VERSION


@probe
def container_image():
    assert db("YIELD 1") == [[1]]  # every probe here runs in the published images


@probe
def metrics():
    url = f"http://127.0.0.1:{ports['graphd_http']}/stats?stats=num_queries.sum.600"
    db("YIELD 1")

    def counted() -> bool:
        with urllib.request.urlopen(url, timeout=20) as reply:
            return int(reply.read().decode().strip().split("=")[1]) > 0

    wait_until(counted)


@probe
def bolt():
    # The port speaks NebulaGraph's own protocol: a Bolt greeting gets no Bolt answer.
    with socket.create_connection(("127.0.0.1", graph_port), timeout=10) as client:
        client.sendall(bytes.fromhex("6060b017") + bytes(3) + b"\x04" + bytes(12))
        try:
            answer = client.recv(64)
        except (ConnectionError, TimeoutError):
            answer = b""
    assert len(answer) != 4, answer


@probe
def command_line():
    address = ("-addr", "graphd0", "-port", "9669", "-u", "root", "-p", "nebula")
    run = ("run", "--rm", "--network", NETWORK, image("console"))
    assert "424242" in docker(*run, *address, "-e", "YIELD 424000 + 242")


@probe
def bulk_import():
    name = space()
    schema("CREATE TAG city(name string)")
    settled('INSERT VERTEX city(name) VALUES "warm":("up")')
    folder = Path(tempfile.mkdtemp())
    (folder / "cities.csv").write_text("haifa,Haifa\nacre,Acre\n")
    (folder / "import.yaml").write_text(
        "client:\n  version: v3\n  address: graphd0:9669\n  user: root\n  password: nebula\n"
        f"manager:\n  spaceName: {name}\n"
        "sources:\n"
        "  - path: ./cities.csv\n"
        "    tags:\n"
        "      - name: city\n"
        "        id: {type: STRING, index: 0}\n"
        "        props: [{name: name, type: STRING, index: 1}]\n"
    )
    folder.chmod(0o755)
    mount = ("--network", NETWORK, "-v", f"{folder}:/data:ro", IMPORTER)
    docker("run", "--rm", *mount, "--config", "/data/import.yaml")
    query = 'FETCH PROP ON city "haifa", "acre" YIELD city.name AS n | ORDER BY $-.n'
    assert db(query) == [["Acre"], ["Haifa"]]


@probe
def on_disk():
    name = space()
    schema("CREATE TAG p(x int)")
    settled('INSERT VERTEX p(x) VALUES "kept":(7)')
    for kind in ("metad", "storaged"):
        docker("restart", containers[kind])
    ports["storaged"] = mapped(containers["storaged"], 19779)

    def back() -> bool:
        client = Client(graph_port)
        client(f"USE {name}")
        return client('FETCH PROP ON p "kept" YIELD p.x') == [[7]]

    wait_until(back, 90)


@contextmanager
def second_graph_service(*flags_: str, options: tuple[str, ...] = ()):
    """Another graph service over the same data, with its own settings."""
    alias = next(names)
    with service("graphd", alias, 9669, *flags_, options=options) as (name, port):
        yield port


@probe
def authentication():
    # Off by default: the first service takes any password.
    Client(graph_port, password="anything")("YIELD 1")
    with second_graph_service("--enable_authorize=true") as port:
        connect(port)
        refused(lambda: Client(port, password="anything"), "password")


@probe
def role_based_access():
    name = space()
    schema("CREATE TAG p(x int)")
    settled('INSERT VERTEX p(x) VALUES "a":(1)')
    db('CREATE USER reader WITH PASSWORD "readerpw"')
    db(f"GRANT ROLE GUEST ON {name} TO reader")
    # The roles are built in.
    refused(lambda: db("CREATE ROLE editor"), "syntaxerror")
    with second_graph_service("--enable_authorize=true") as port:
        connect(port)
        reader = connect(port, user="reader", password="readerpw")
        wait_until(lambda: reader(f"USE {name}") == [])
        assert reader('FETCH PROP ON p "a" YIELD p.x') == [[1]]
        refused(lambda: reader('INSERT VERTEX p(x) VALUES "b":(2)'), "permission")


@probe
def encryption_in_transit():
    folder = Path(tempfile.mkdtemp())
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", "/CN=127.0.0.1", "-keyout", folder / "key.pem", "-out", folder / "cert.pem"],
        check=True, capture_output=True,
    )  # fmt: skip
    folder.chmod(0o755)
    for path in folder.iterdir():
        path.chmod(0o644)
    settings = (
        "--enable_graph_ssl=true",
        "--cert_path=/certs/cert.pem",
        "--key_path=/certs/key.pem",
    )
    options = ("-v", f"{folder}:/certs:ro")
    with second_graph_service(*settings, options=options) as port:
        tls = SSL_config()
        tls.cert_reqs = ssl.CERT_NONE  # the certificate is made for this run
        assert connect(port, tls=tls)("YIELD 1") == [[1]]
        refused(lambda: Client(port), "status: BAD")


@contextmanager
def cluster():
    docker("network", "create", NETWORK)
    try:
        with service("metad", "metad0", 19559) as (containers["metad"], meta_port):
            # The other services give up if the meta service is not yet listening.
            status = f"http://127.0.0.1:{meta_port}/status"
            wait_until(lambda: "running" in str(urllib.request.urlopen(status).read()), 90)
            with (
                service("storaged", "storaged0", 19779) as (
                    containers["storaged"],
                    ports["storaged"],
                ),
                service("graphd", "graphd0", 9669, options=("-p", "127.0.0.1::19669")) as (
                    containers["graphd"],
                    port,
                ),
            ):
                ports["graphd_http"] = mapped(containers["graphd"], 19669)
                client = connect(port)
                wait_until(lambda: client('ADD HOSTS "storaged0":9779') == [], 90)
                wait_until(lambda: any("ONLINE" in row for row in client("SHOW HOSTS")), 90)
                yield client, port
    finally:
        wait_until(lambda: docker("network", "rm", NETWORK), 30)


if __name__ == "__main__":
    with cluster() as (db, graph_port):
        main("NebulaGraph", VERSION)
