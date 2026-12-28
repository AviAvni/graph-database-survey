# /// script
# requires-python = ">=3.12"
# dependencies = ["falkordb==1.8.2"]
# ///
"""Confirms FalkorDB features by running them. Needs Docker: uv run probes/probe_falkordb.py"""

import itertools
import json
import socket
import subprocess
import threading
import urllib.parse
import urllib.request

from common import container, main, probe, refused, wait_until
from falkordb import FalkorDB

VERSION = "6.4.0"
IMAGE = f"falkordb/falkordb:{VERSION}"
names = (f"probe{i}" for i in itertools.count())
db: FalkorDB


def connect(port: int, **options) -> FalkorDB:
    wait_until(lambda: FalkorDB(port=port, **options).connection.ping())
    return FalkorDB(port=port, **options)


def graph(*setup: str):
    """A new graph after running the setup queries."""
    new = db.select_graph(next(names))
    for query in setup:
        new.query(query)
    return new


def rows(on, query: str) -> list:
    return on.query(query).result_set


@probe
def property_graph():
    g = graph("CREATE (:A {x: 1})-[:R {y: 2}]->(:B)")
    assert rows(g, "MATCH (a:A)-[r:R]->(:B) RETURN a.x, r.y") == [[1, 2]]


@probe
def typed_schema():
    # Nothing stops one property from holding two types.
    g = graph("CREATE (:A {x: 1}), (:A {x: 'text'})")
    assert rows(g, "MATCH (a:A) RETURN count(a.x)") == [[2]]


@probe
def constraints():
    g = graph("CREATE (:P {id: 1})")
    g.create_node_unique_constraint("P", "id")
    g.create_node_mandatory_constraint("P", "id")
    active = "CALL db.constraints() YIELD status WHERE status = 'OPERATIONAL' RETURN count(*)"
    wait_until(lambda: rows(g, active) == [[2]])
    refused(lambda: g.query("CREATE (:P {id: 1})"), "unique constraint violation")
    refused(lambda: g.query("CREATE (:P {x: 1})"), "mandatory constraint violation")


@probe
def nested_values():
    g = graph("CREATE (:A {list: [1, [2, 3]]})")
    assert rows(g, "MATCH (a:A) RETURN a.list") == [[[1, [2, 3]]]]
    refused(lambda: g.query("CREATE (:A {map: {x: 1}})"), "property values can only be")


@probe
def temporal_spatial():
    g = graph("CREATE (:A {d: date('2026-12-27'), p: point({latitude: 32, longitude: 34})})")
    query = "MATCH (a:A) RETURN a.d.year, distance(a.p, point({latitude: 33, longitude: 34}))"
    year, meters = rows(g, query)[0]
    assert year == 2026 and 110_000 < meters < 112_500


@probe
def opencypher():
    g = graph("UNWIND range(1, 4) AS i MERGE (:N {id: i})", "MATCH (n:N {id: 4}) DELETE n")
    query = "MATCH (n:N) WITH n ORDER BY n.id DESC RETURN collect(n.id), sum(n.id)"
    assert rows(g, query) == [[[3, 2, 1], 6]]
    # The coverage page lists label expressions as unsupported.
    refused(lambda: g.query("MATCH (n:N&!M) RETURN n"), "invalid input")


CHAIN = (
    "UNWIND range(1, 5) AS i CREATE (:N {id: i})",
    "MATCH (a:N), (b:N) WHERE b.id = a.id + 1 CREATE (a)-[:R]->(b)",
)


@probe
def variable_length_paths():
    query = "MATCH (:N {id: 1})-[:R*1..3]->(b) RETURN b.id ORDER BY b.id"
    assert rows(graph(*CHAIN), query) == [[2], [3], [4]]


@probe
def shortest_paths():
    query = "MATCH (a:N {id: 1}), (b:N {id: 5}) RETURN length(shortestPath((a)-[:R*]->(b)))"
    assert rows(graph(*CHAIN), query) == [[4]]
    # The direct road is longer than the detour.
    roads = graph(
        "CREATE (a:N {id: 1})-[:R {km: 10}]->(b:N {id: 2}),"
        " (a)-[:R {km: 1}]->(:N {id: 3})-[:R {km: 1}]->(b)"
    )
    query = (
        "MATCH (a:N {id: 1}), (b:N {id: 2}) CALL algo.SPpaths({sourceNode: a, targetNode: b,"
        " relTypes: ['R'], weightProp: 'km'}) YIELD path, pathWeight"
        " RETURN length(path), pathWeight"
    )
    assert rows(roads, query) == [[2, 2]]


@probe
def user_functions():
    script = "function twice(x) { return x * 2 } falkor.register('twice', twice);"
    db.connection.execute_command("GRAPH.UDF", "LOAD", "REPLACE", "probe", script)
    assert rows(graph(), "RETURN probe.twice(21)") == [[42]]


@probe
def graph_algorithms():
    g = graph("CREATE (:N)-[:R]->(:N), (:N)")
    ranks = rows(g, "CALL algo.pageRank('N', 'R') YIELD node, score RETURN count(node)")
    assert ranks == [[3]]
    query = "CALL algo.WCC(null) YIELD componentId RETURN count(DISTINCT componentId)"
    assert rows(g, query) == [[2]]
    query = "CALL algo.betweenness(null) YIELD node, score RETURN count(node)"
    assert rows(g, query) == [[3]]


def vector_graph():
    return graph(
        "CREATE VECTOR INDEX FOR (d:D) ON (d.v)"
        " OPTIONS {dimension: 2, similarityFunction: 'euclidean'}",
        "CREATE (:D {id: 1, v: vecf32([1, 0])})-[:R]->(:X {name: 'near'}),"
        " (:D {id: 2, v: vecf32([0, 9])})",
    )


NEAREST = "CALL db.idx.vector.queryNodes('D', 'v', 1, vecf32([1, 0.1])) YIELD node "


@probe
def vector_index():
    g = vector_graph()
    wait_until(lambda: rows(g, NEAREST + "RETURN node.id") == [[1]])


@probe
def graph_vector_queries():
    g = vector_graph()
    wait_until(lambda: rows(g, NEAREST + "MATCH (node)-[:R]->(x) RETURN x.name") == [["near"]])


@probe
def full_text_index():
    g = graph(
        "CREATE FULLTEXT INDEX FOR (d:D) ON (d.t)",
        "CREATE (:D {id: 1, t: 'a long text that mentions a graph once among many other words'}),"
        " (:D {id: 2, t: 'graph databases store a graph'}), (:D {id: 3, t: 'cooking'})",
    )
    query = (
        "CALL db.idx.fulltext.queryNodes('D', 'graph') YIELD node, score"
        " RETURN node.id ORDER BY score DESC"
    )
    wait_until(lambda: rows(g, query) == [[2], [1]])


@probe
def property_indexes():
    g = graph("UNWIND range(1, 100) AS i CREATE (:N {id: i})", "CREATE INDEX FOR (n:N) ON (n.id)")
    query = "MATCH (n:N) WHERE n.id > 90 RETURN count(n)"
    wait_until(lambda: "Index Scan" in str(g.explain(query)))
    assert rows(g, query) == [[10]]


@probe
def query_plans():
    g = graph("CREATE (:N)")
    assert "Label Scan" in str(g.explain("MATCH (n:N) RETURN n"))
    assert "Label Scan" in str(g.profile("MATCH (n:N) RETURN n"))


@probe
def slow_query_log():
    query = "UNWIND range(1, 3000000) AS i WITH i WHERE i % 7 = 0 RETURN sum(i)"
    g = graph(query)
    wait_until(lambda: any(query in entry for entry in g.slowlog()))


@probe
def acid():
    # One query is undone as a whole.
    g = graph("CREATE (:Seed)")
    refused(lambda: g.query("UNWIND [1, 0] AS x CREATE (:T {v: 1 / x})"), "division by zero")
    assert rows(g, "MATCH (t:T) RETURN count(t)") == [[0]]
    # In MULTI/EXEC, the first query stays when the second one fails.
    block = db.connection.pipeline(transaction=True)
    block.execute_command("GRAPH.QUERY", g.name, "CREATE (:T)")
    block.execute_command("GRAPH.QUERY", g.name, "CREATE (:T {v: {map: 1}})")
    refused(block.execute, "property values can only be")
    assert rows(g, "MATCH (t:T) RETURN count(t)") == [[1]]
    # The log that makes each write durable is off by default.
    assert db.connection.config_get("appendonly") == {"appendonly": "no"}


@probe
def durability_settings():
    with container(IMAGE, 6379, "-e", "BROWSER=0") as (_, port):
        server = connect(port).connection
        server.config_set("appendonly", "yes")
        for policy in ("always", "everysec", "no"):
            server.config_set("appendfsync", policy)
            assert server.config_get("appendfsync") == {"appendfsync": policy}


@probe
def in_memory():
    with container(IMAGE, 6379, "-e", "BROWSER=0") as (name, port):
        memory = connect(port)
        memory.connection.config_set("save", "")
        memory.select_graph("g").query("CREATE (:N)")
        listing = ["docker", "exec", name, "ls", "/var/lib/falkordb/data"]
        assert subprocess.run(listing, capture_output=True, text=True, check=True).stdout == ""


@probe
def online_backup():
    g, stop, written = graph("CREATE (:Seed)"), threading.Event(), [0]

    def write():
        while not stop.is_set():
            g.query("CREATE (:W)")
            written[0] += 1

    writer = threading.Thread(target=write)
    writer.start()
    try:
        wait_until(lambda: written[0] > 20)
        before, last = written[0], db.connection.lastsave()
        db.connection.bgsave()
        wait_until(lambda: not db.connection.info("persistence")["rdb_bgsave_in_progress"])
        assert db.connection.info("persistence")["rdb_last_bgsave_status"] == "ok"
        assert db.connection.lastsave() >= last
        wait_until(lambda: written[0] > before)
    finally:
        stop.set()
        writer.join()


@probe
def server():
    assert db.connection.ping()
    modules = db.connection.execute_command("MODULE", "LIST")
    major, minor, patch = map(int, VERSION.split("."))
    assert str(major * 10000 + minor * 100 + patch) in str(modules)


@probe
def container_image():
    assert db.connection.ping()  # every probe here runs in the published image


@probe
def authentication():
    options = ("-e", "BROWSER=0", "-e", "VALKEY_ARGS=--requirepass secret")
    with container(IMAGE, 6379, *options) as (_, port):
        assert connect(port, password="secret").select_graph("g").query("RETURN 1").result_set
        refused(lambda: FalkorDB(port=port).select_graph("g").query("RETURN 1"), "auth")


@probe
def role_based_access():
    g = graph("CREATE (:N)")
    admin = db.connection
    commands = ("+GRAPH.RO_QUERY", "+info")
    admin.execute_command("ACL", "SETUSER", "reader", "on", ">pw", f"~{g.name}", *commands)
    options = admin.connection_pool.connection_kwargs
    reader = FalkorDB(port=options["port"], username="reader", password="pw")
    allowed = reader.select_graph(g.name)
    assert allowed.ro_query("MATCH (n) RETURN count(n)").result_set == [[1]]
    refused(lambda: allowed.query("CREATE (:N)"), "no permissions")
    other = reader.select_graph(graph("CREATE (:N)").name)
    refused(lambda: other.ro_query("MATCH (n) RETURN n"), "no permissions")


@probe
def encryption_in_transit():
    with container(IMAGE, 6379, "-e", "BROWSER=0", "-e", "TLS=1") as (_, port):
        # The first start creates certificates, which can take a while.
        secure = {"port": port, "ssl": True, "ssl_cert_reqs": "none"}
        wait_until(lambda: FalkorDB(**secure).connection.ping(), 120)
        assert FalkorDB(**secure).select_graph("g").query("RETURN 1").result_set == [[1]]
        refused(lambda: FalkorDB(port=port).connection.ping(), "connection")


@probe
def bolt():
    options = ("-e", "BROWSER=0", "-e", "FALKORDB_ARGS=BOLT_PORT 7687", "-p", "127.0.0.1::6379")
    with container(IMAGE, 7687, *options) as (name, port):
        listing = ["docker", "port", name, "6379"]
        redis = subprocess.run(listing, capture_output=True, text=True, check=True).stdout
        connect(int(redis.split()[0].rsplit(":", 1)[1]))
        # Docker accepts the connection, but nothing behind it answers the Bolt greeting.
        with socket.create_connection(("127.0.0.1", port), timeout=5) as bolt_client:
            bolt_client.sendall(bytes.fromhex("6060b017") + bytes(3) + b"\x04" + bytes(12))
            try:
                answer = bolt_client.recv(4)
            except ConnectionError:
                answer = b""
        assert answer == b"", "Bolt answered: update the entry"


@probe
def http_api():
    with container(IMAGE, 3000, "-e", "VALKEY_ARGS=--requirepass secret") as (_, port):
        base = f"http://127.0.0.1:{port}/api"
        login = {
            "username": "default", "password": "secret", "name": "probe", "ttlSeconds": 600,
            "host": "localhost", "port": "6379", "tls": "false",
        }  # fmt: skip
        headers = {"Content-Type": "application/json"}

        def call(url: str, data: bytes | None = None) -> str:
            request = urllib.request.Request(url, data, headers)
            return urllib.request.urlopen(request, timeout=20).read().decode()

        answer = []

        def sign_in() -> bool:
            answer.append(call(f"{base}/auth/tokens/credentials", json.dumps(login).encode()))
            return True

        wait_until(sign_in, 60)
        headers["Authorization"] = f"Bearer {json.loads(answer[-1])['token']}"
        call(f"{base}/graph/probe", b"{}")  # creates the graph
        query = urllib.parse.urlencode({"query": "RETURN 40 + 2 AS n", "timeout": 5000})
        reply = call(f"{base}/graph/probe?{query}")
        assert "event: result" in reply and "42" in reply, reply


if __name__ == "__main__":
    with container(IMAGE, 6379, "-e", "BROWSER=0") as (_, main_port):
        db = connect(main_port)
        main("FalkorDB", VERSION)
