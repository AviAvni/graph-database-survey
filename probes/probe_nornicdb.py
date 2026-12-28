# /// script
# requires-python = ">=3.12"
# dependencies = ["neo4j==6.4.1"]
# ///
"""Confirms NornicDB features by running them. Needs Docker and openssl:
uv run probes/probe_nornicdb.py"""

import datetime
import json
import platform
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from common import container, main, probe, refused, wait_until
from neo4j import Driver, GraphDatabase

VERSION = "1.5.6"
# The headless images leave out the web interface and the models.
IMAGE = (
    f"timothyswt/nornicdb-arm64-metal-headless:v{VERSION}@sha256:"
    "a6378eb2eaeded19b0d010e55c59501436e131fe16761c16ff9f54f9b8766cb7"
    if platform.machine() in ("arm64", "aarch64")
    else f"timothyswt/nornicdb-amd64-cpu-headless:v{VERSION}@sha256:"
    "449bb0314e97706d472cf35b6e74b3722655c9609755ab62daa6c353675c603d"
)
PASSWORD = "probe-password-1"


class Server:
    """A running container, with its Bolt, HTTP and metrics ports."""

    def __init__(self, name: str, auth: tuple[str, str], scheme: str):
        self.name, self.auth, self.scheme = name, auth, scheme
        self.open()

    def port(self, port: int) -> int:
        listing = ["docker", "port", self.name, str(port)]
        text = subprocess.run(listing, check=True, capture_output=True, text=True).stdout
        return int(text.split()[0].rsplit(":", 1)[1])

    def driver(self, auth: tuple[str, str]) -> Driver:
        address = f"{self.scheme}://127.0.0.1:{self.port(7687)}"
        return GraphDatabase.driver(address, auth=auth, max_transaction_retry_time=1)

    def open(self) -> None:
        def ready() -> bool:
            with self.driver(self.auth) as driver:
                driver.verify_connectivity()
            return True

        wait_until(ready, 60)
        self.bolt = self.driver(self.auth)

    def restart(self) -> None:
        """Kills the server without a clean shutdown and starts it again."""
        self.bolt.close()
        restart = ["docker", "restart", "--signal", "KILL", self.name]
        subprocess.run(restart, check=True, capture_output=True)
        self.open()

    def rows(self, query: str, **values) -> list[list]:
        with self.bolt.session() as session:
            return [record.values() for record in session.run(query, values)]

    def plan(self, query: str) -> str:
        with self.bolt.session() as session:
            summary = session.run(query).consume()
        return str(summary.profile or summary.plan)

    def http(self, path: str, body: object = None, token: str = "") -> str:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(f"http://127.0.0.1:{self.port(7474)}{path}", data, headers)
        return urllib.request.urlopen(request, timeout=20).read().decode()

    def inside(self, *command: str) -> str:
        run = ["docker", "exec", self.name, *command]
        return subprocess.run(run, check=True, capture_output=True, text=True).stdout

    def logs(self) -> str:
        done = subprocess.run(["docker", "logs", self.name], capture_output=True, text=True)
        return done.stdout + done.stderr


@contextmanager
def nornicdb(
    *options: str, auth: tuple[str, str] = ("", ""), scheme: str = "bolt"
) -> Iterator[Server]:
    publish = ("-p", "127.0.0.1::7474", "-p", "127.0.0.1::9090")
    with container(IMAGE, 7687, *publish, *options) as (name, _):
        server = Server(name, auth, scheme)
        try:
            yield server
        finally:
            server.bolt.close()


@contextmanager
def secured() -> Iterator[Server]:
    """A server with authentication on, which also makes it insist on TLS."""
    with tempfile.TemporaryDirectory() as folder:
        key, certificate = Path(folder) / "key.pem", Path(folder) / "cert.pem"
        openssl = "openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=localhost"
        command = [*openssl.split(), "-keyout", key, "-out", certificate]
        subprocess.run(command, check=True, capture_output=True)
        Path(folder).chmod(0o755)
        key.chmod(0o644)
        settings = (
            "NORNICDB_NO_AUTH=false",
            f"NORNICDB_AUTH=admin/{PASSWORD}",
            "NORNICDB_CORS_ORIGINS=http://127.0.0.1",
            "NORNICDB_HTTP_TRUSTED_PROXIES=172.16.0.0/12",
            "NORNICDB_BOLT_TLS_ENABLED=true",
            "NORNICDB_BOLT_TLS_REQUIRE=true",
            "NORNICDB_BOLT_TLS_CERT=/tls/cert.pem",
            "NORNICDB_BOLT_TLS_KEY=/tls/key.pem",
        )
        options = [word for setting in settings for word in ("-e", setting)]
        mount = ("-v", f"{folder}:/tls:ro")
        with nornicdb(*mount, *options, auth=("admin", PASSWORD), scheme="bolt+ssc") as server:
            yield server


db: Server


def rows(query: str, **values) -> list[list]:
    return db.rows(query, **values)


@probe
def property_graph():
    rows("CREATE (:PgA {x: 1})-[:R {y: 2}]->(:PgB)")
    assert rows("MATCH (a:PgA)-[r:R]->(:PgB) RETURN a.x, r.y") == [[1, 2]]


@probe
def typed_schema():
    rows("CREATE CONSTRAINT FOR (c:City) REQUIRE c.name IS :: STRING")
    rows("CREATE (:City {name: 'Malmö'})")
    refused(lambda: rows("CREATE (:City {name: 5})"), "must be STRING")


@probe
def constraints():
    rows("CREATE CONSTRAINT FOR (p:P) REQUIRE p.id IS UNIQUE")
    rows("CREATE CONSTRAINT FOR (p:P) REQUIRE p.id IS NOT NULL")
    rows("CREATE (:P {id: 1})")
    refused(lambda: rows("CREATE (:P {id: 1})"), "already exists")
    refused(lambda: rows("CREATE (:P {x: 1})"), "required but missing")


@probe
def nested_values():
    rows("CREATE (:Nest {list: [1, 2]})")
    assert rows("MATCH (a:Nest) RETURN a.list") == [[[1, 2]]]
    refused(lambda: rows("CREATE (:Nest {list: [1, [2, 3]]})"), "unsupported type List")
    refused(lambda: rows("CREATE (:Nest {map: {x: 1}})"), "unsupported type Map")


@probe
def temporal_spatial():
    rows("CREATE (:When {d: date('2026-12-27'), p: point({latitude: 32, longitude: 34})})")
    query = (
        "MATCH (a:When) RETURN a.d.year, point.distance(a.p, point({latitude: 33, longitude: 34}))"
    )
    year, meters = rows(query)[0]
    assert year == 2026 and 110_000 < meters < 112_500


@probe
def opencypher():
    rows("UNWIND range(1, 4) AS i MERGE (:Oc {id: i})")
    rows("MATCH (n:Oc {id: 4}) DELETE n")
    query = "MATCH (n:Oc) WITH n ORDER BY n.id DESC RETURN collect(n.id), sum(n.id)"
    assert rows(query) == [[[3, 2, 1], 6]]


def chain(label: str) -> None:
    rows(f"UNWIND range(1, 5) AS i CREATE (:{label} {{id: i}})")
    rows(f"MATCH (a:{label}), (b:{label}) WHERE b.id = a.id + 1 CREATE (a)-[:R]->(b)")


@probe
def gql():
    # Path selectors and quantified paths come from GQL.
    chain("Gql")
    query = "MATCH ANY SHORTEST (a:Gql {id: 1})-[:R]->{1,3}(b) RETURN b.id ORDER BY b.id"
    assert rows(query) == [[2], [3], [4]]
    # GQL's INSERT statement and session commands are not there.
    refused(lambda: rows("INSERT (:Gql {id: 6})"), "must start with a valid clause")
    refused(lambda: rows("SESSION CLOSE"), "must start with a valid clause")


@probe
def variable_length_paths():
    chain("Var")
    query = "MATCH (:Var {id: 1})-[:R*1..3]->(b) RETURN b.id ORDER BY b.id"
    assert rows(query) == [[2], [3], [4]]


@probe
def shortest_paths():
    chain("Short")
    query = (
        "MATCH (a:Short {id: 1}), (b:Short {id: 5})"
        " MATCH p = shortestPath((a)-[:R*]->(b)) RETURN length(p)"
    )
    assert rows(query) == [[4]]
    # The direct road is longer than the detour.
    rows(
        "CREATE (a:Road {id: 1})-[:S {km: 10}]->(b:Road {id: 2}),"
        " (a)-[:S {km: 1}]->(:Road {id: 3})-[:S {km: 1}]->(b)"
    )
    query = (
        "MATCH (a:Road {id: 1}), (b:Road {id: 2})"
        " CALL apoc.algo.dijkstra(a, b, 'S>', 'km') YIELD path, weight RETURN path, weight"
    )
    [[path, weight]] = rows(query)
    assert len(path) == 3 and weight == 2, (path, weight)


@probe
def graph_algorithms():
    rows("CREATE (:Alg {n: 'a'})-[:L]->(:Alg {n: 'b'})-[:L]->(:Alg {n: 'c'}), (:Alg {n: 'd'})")

    def scores(call: str, value: str) -> dict:
        return dict(
            rows(f"CALL apoc.algo.{call}(['Alg']) YIELD node, {value} RETURN node.n, {value}")
        )

    rank = scores("pageRank", "score")
    assert rank["c"] > rank["b"] > rank["a"], rank
    between = scores("betweenness", "score")
    assert between["b"] > 0 == between["a"], between
    part = scores("wcc", "componentId")
    assert part["a"] == part["b"] == part["c"] != part["d"], part


def vectors(label: str) -> str:
    """Creates a vector index and gives the query for the node nearest to [0.1, 1]."""
    rows(
        f"CREATE VECTOR INDEX near_{label} FOR (d:{label}) ON (d.v) OPTIONS"
        " {indexConfig: {`vector.dimensions`: 2, `vector.similarity_function`: 'cosine'}}"
    )
    rows(
        f"CREATE (:{label} {{id: 1, v: [1.0, 0.0]}})-[:R]->(:X {{name: 'first'}}),"
        f" (:{label} {{id: 2, v: [0.0, 9.0]}})-[:R]->(:X {{name: 'second'}})"
    )
    return f"CALL db.index.vector.queryNodes('near_{label}', 1, [0.1, 1.0]) YIELD node "


@probe
def vector_index():
    nearest = vectors("Vec")
    wait_until(lambda: rows(nearest + "RETURN node.id") == [[2]])


@probe
def graph_vector_queries():
    nearest = vectors("Mix")
    wait_until(lambda: rows(nearest + "MATCH (node)-[:R]->(x) RETURN x.name") == [["second"]])


@probe
def full_text_index():
    rows("CREATE FULLTEXT INDEX words FOR (d:Text) ON EACH [d.t]")
    rows(
        "CREATE (:Text {id: 1, t: 'one Graph among many other words'}),"
        " (:Text {id: 2, t: 'graph graph graph'}), (:Text {id: 3, t: 'cooking'})"
    )
    query = (
        "CALL db.index.fulltext.queryNodes('words', 'graph') YIELD node, score"
        " RETURN node.id ORDER BY score DESC"
    )
    wait_until(lambda: rows(query) == [[2], [1]])


@probe
def property_indexes():
    rows("UNWIND range(1, 1000) AS i CREATE (:Ix {id: i})")
    query = "MATCH (n:Ix) WHERE n.id > 990 RETURN count(n)"
    before = db.plan("EXPLAIN " + query)
    rows("CREATE INDEX ids FOR (n:Ix) ON (n.id)")
    plan = db.plan("EXPLAIN " + query)
    assert "Index" in plan and plan != before, (before, plan)
    assert rows(query) == [[10]]


@probe
def query_plans():
    rows("CREATE (:Plan)")
    assert "NodeByLabelScan" in db.plan("EXPLAIN MATCH (n:Plan) RETURN n")
    profile = db.plan("PROFILE MATCH (n:Plan) RETURN n")
    assert "NodeByLabelScan" in profile and "dbHits" in profile, profile


@probe
def acid():
    # Partial: the log is synced on a timer, which the server says when it starts. That a power
    # loss can then lose commits is documented, not shown. The restart below only kills the process.
    assert "WAL enabled, batch sync: 100ms" in db.logs()
    with db.bolt.session() as session:
        transaction = session.begin_transaction()
        transaction.run("CREATE (:Tx)").consume()
        transaction.run("CREATE (:Tx)").consume()
        transaction.rollback()
        assert rows("MATCH (t:Tx) RETURN count(t)") == [[0]]
        transaction = session.begin_transaction()
        transaction.run("CREATE (:Tx)").consume()
        transaction.run("CREATE (:Tx)").consume()
        transaction.commit()
    db.restart()
    assert rows("MATCH (t:Tx) RETURN count(t)") == [[2]]


@probe
def isolation_level():
    count = "MATCH (n:Iso) RETURN count(n)"
    rows("CREATE (:Iso)")
    with db.bolt.session() as session:
        reader = session.begin_transaction()
        assert reader.run(count).single()[0] == 1
        rows("CREATE (:Iso)")
        assert reader.run(count).single()[0] == 1
        reader.commit()
    assert rows(count) == [[2]]


@probe
def concurrent_writers():
    rows("CREATE (:Two {id: 1}), (:Two {id: 2})")
    change = "MATCH (s:Two {id: $id}) SET s.v = $id"
    with db.bolt.session() as a, db.bolt.session() as b:
        # Both transactions have written before either one commits.
        first, second = a.begin_transaction(), b.begin_transaction()
        first.run(change, id=1).consume()
        second.run(change, id=2).consume()
        first.commit()
        second.commit()
    assert rows("MATCH (s:Two) RETURN sum(s.v)") == [[3]]


@probe
def on_disk():
    rows("CREATE (:Kept {x: 42})")
    db.restart()
    assert rows("MATCH (k:Kept) RETURN k.x") == [[42]]


@probe
def durability_settings():
    assert "batch sync: 100ms" in db.logs()
    with nornicdb("-e", "NORNICDB_STRICT_DURABILITY=true") as strict:
        assert "batch sync: 100ms" not in strict.logs(), strict.logs()
        strict.rows("CREATE (:N)")
        assert strict.rows("MATCH (n) RETURN count(n)") == [[1]]


@probe
def time_travel():
    with nornicdb("-e", "NORNICDB_MVCC_RETENTION_MAX_VERSIONS=100") as kept:
        kept.rows("CREATE (:Account {id: 1, balance: 100}), (:Account {id: 2, balance: 7})")
        time.sleep(1)
        at = datetime.datetime.now(datetime.UTC).isoformat()
        time.sleep(1)
        kept.rows("MATCH (a:Account {id: 1}) SET a.balance = 200")
        kept.rows("MATCH (a:Account {id: 2}) DELETE a")
        read = "MATCH (a:Account) RETURN a.balance AS balance"
        query = "CALL db.temporal.asOf($at, $read, {}) YIELD row RETURN row"
        # The old balance is there, but the account deleted since then is not.
        assert kept.rows(query, at=at, read=read) == [[{"balance": 100}]]
        assert kept.rows(read) == [[200]]


@probe
def change_stream():
    rows("ALTER DATABASE nornic SET OPTION txLogEnrichment 'FULL'")
    [[cursor]] = rows("CALL db.cdc.current() YIELD id")
    rows("CREATE (:Changed {x: 1})")
    [[event]] = rows("CALL db.cdc.query($cursor) YIELD event RETURN event", cursor=cursor)
    assert event["operation"] == "c" and event["state"]["after"]["properties"] == {"x": 1}


@probe
def mcp_server():
    reply = db.http("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert "store" in [tool["name"] for tool in json.loads(reply)["result"]["tools"]], reply


@probe
def server():
    assert rows("CALL dbms.components()")[0][:2] == ["NornicDB", [VERSION]]


@probe
def container_image():
    assert f"v{VERSION}" in db.inside("/app/nornicdb", "version")  # the published image


@probe
def bolt():
    db.bolt.verify_connectivity()
    assert rows("UNWIND [1, 2] AS n RETURN sum(n)") == [[3]]


@probe
def http_api():
    reply = db.http("/db/nornic/tx/commit", {"statements": [{"statement": "RETURN 40 + 2"}]})
    assert json.loads(reply)["results"][0]["data"][0]["row"] == [42], reply


@probe
def command_line():
    pipe = "printf 'RETURN 40 + 2 AS answer\\nexit\\n'"
    script = f"{pipe} | /app/nornicdb shell --data-dir /tmp/x 2>&1"
    run = ["docker", "run", "--rm", "--memory", "2g", "--entrypoint", "sh", IMAGE, "-c", script]
    text = subprocess.run(run, check=True, capture_output=True, text=True).stdout
    assert "answer\n------\n42\n" in text, text


@probe
def export():
    rows("CREATE (:Out {name: 'Malmö'})-[:OUT_TO]->(:Out {name: 'Lund'})")
    [[text]] = rows("CALL apoc.export.json.all(null, {stream: true}) YIELD data RETURN data")
    data = json.loads(text)
    names = {node["properties"].get("name") for node in data["nodes"]}
    assert {"Malmö", "Lund"} <= names and "OUT_TO" in text, text[:500]


@probe
def metrics():
    address = f"http://127.0.0.1:{db.port(9090)}/metrics"
    text = urllib.request.urlopen(address, timeout=10).read().decode()
    assert "# TYPE nornicdb_bolt_message_duration_seconds histogram" in text, text[:500]


@probe
def slow_query_log():
    with nornicdb("-e", "NORNICDB_SLOW_QUERY_THRESHOLD=1ms") as logging:
        logging.rows("UNWIND range(1, 300000) AS i WITH i WHERE i % 7 = 0 RETURN sum(i) AS slow")
        wait_until(lambda: '"msg":"slow query"' in logging.logs() and "slow" in logging.logs())


@probe
def encryption_at_rest():
    # The marker is readable in the data files of a plain server, but not of an encrypted one.
    find = "grep -r -a -l probe-marker-text /data --exclude-dir=audit | head -1"
    settings = ("NORNICDB_ENCRYPTION_ENABLED=true", f"NORNICDB_ENCRYPTION_PASSWORD={PASSWORD}")
    options = [word for setting in settings for word in ("-e", setting)]
    for extra, readable in (((), True), (options, False)):
        with nornicdb(*extra) as store:
            store.rows("CREATE (:Secret {v: 'probe-marker-text'})")
            assert store.rows("MATCH (s:Secret) RETURN s.v") == [["probe-marker-text"]]
            time.sleep(1)
            found = store.inside("sh", "-c", find)
            assert bool(found) == readable, (extra, found)


@probe
def authentication():
    with secured() as server:
        assert server.rows("RETURN 1") == [[1]]
        with server.driver(("admin", "wrong-password-1")) as wrong:
            refused(lambda: wrong.execute_query("RETURN 1"), "invalid credentials")
        query = {"statements": [{"statement": "RETURN 1"}]}
        refused(lambda: server.http("/db/nornic/tx/commit", query), "401")


@probe
def encryption_in_transit():
    with secured() as server:
        assert server.rows("RETURN 1") == [[1]]
        server.scheme = "bolt"
        with server.driver(server.auth) as plain:
            refused(lambda: plain.execute_query("RETURN 1"), "connection")


@probe
def role_based_access():
    with secured() as server:
        login = {"username": "admin", "password": PASSWORD}
        token = json.loads(server.http("/auth/token", login))["access_token"]
        viewer = {"username": "view", "password": "view-password-1", "roles": ["viewer"]}
        server.http("/auth/users", viewer, token)
        with server.driver(("view", "view-password-1")) as driver:
            assert driver.execute_query("RETURN 1").records[0][0] == 1
            refused(lambda: driver.execute_query("CREATE (:N)"), "write permission")


@probe
def audit_log():
    with secured() as server:
        server.rows("CREATE (:Audited)")
        with server.driver(("intruder", "wrong-password-1")) as wrong:
            refused(lambda: wrong.execute_query("RETURN 1"), "invalid credentials")

        def recorded() -> bool:
            text = server.inside("cat", "/data/audit/audit.log")
            events = [json.loads(line) for line in text.splitlines()]
            return any(e["type"] == "LOGIN_FAILED" for e in events) and any(
                e.get("action") == "statement_write" and e.get("username") == "admin"
                for e in events
            )

        wait_until(recorded)


if __name__ == "__main__":
    with nornicdb() as db:
        main("NornicDB", VERSION)
