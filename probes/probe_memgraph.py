# /// script
# requires-python = ">=3.12"
# dependencies = ["neo4j==6.4.1"]
# ///
"""Confirms Memgraph Community features by running them. Needs Docker:
uv run probes/probe_memgraph.py"""

import subprocess
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from common import container, main, probe, refused, wait_until
from neo4j import Driver, GraphDatabase

VERSION = "3.15.0"
IMAGE = f"memgraph/memgraph:{VERSION}"
QUIET = "--telemetry-enabled=false"
LICENCE = "requires an enterprise"
db: Driver
server_id: str


def published(name: str) -> int:
    listing = ["docker", "port", name, "7687"]
    text = subprocess.run(listing, check=True, capture_output=True, text=True).stdout
    return int(text.split()[0].rsplit(":", 1)[1])


def connect(port: int, scheme: str = "bolt", auth: tuple[str, str] = ("", "")) -> Driver:
    address = f"{scheme}://127.0.0.1:{port}"

    def ready() -> bool:
        with GraphDatabase.driver(address, auth=auth) as driver:
            driver.verify_connectivity()
        return True

    wait_until(ready, 60)
    return GraphDatabase.driver(address, auth=auth, notifications_min_severity="OFF")


@contextmanager
def memgraph(*flags: str) -> Iterator[tuple[str, Driver]]:
    with container(IMAGE, 7687, command=(QUIET, *flags)) as (name, port):
        with connect(port) as driver:
            yield name, driver


def rows(query: str, on: Driver | None = None, **values) -> list[list]:
    """Runs one auto-commit query, which is what Memgraph wants for schema changes."""
    with (on or db).session() as session:
        return [record.values() for record in session.run(query, values)]


def graph(*setup: str) -> None:
    """Empties the database, then runs the setup queries."""
    for query in ("MATCH (n) DETACH DELETE n", "DROP ALL INDEXES", "DROP ALL CONSTRAINTS", *setup):
        rows(query)


def inside(name: str, *command: str, text: str | None = None) -> str:
    run = ["docker", "exec", "-i", name, *command]
    done = subprocess.run(run, input=text, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr or done.stdout
    return done.stdout


def killed_and_restarted(name: str) -> Driver:
    """Stops the server without a clean shutdown and starts it again."""
    restart = ["docker", "restart", "--signal", "KILL", name]
    subprocess.run(restart, check=True, capture_output=True)
    return connect(published(name))


@probe
def property_graph():
    graph("CREATE (:A {x: 1})-[:R {y: 2}]->(:B)")
    assert rows("MATCH (a:A)-[r:R]->(:B) RETURN a.x, r.y") == [[1, 2]]


@probe
def typed_schema():
    graph("CREATE CONSTRAINT ON (c:City) ASSERT c.name IS TYPED STRING")
    rows("CREATE (:City {name: 'Malmö'})")
    refused(lambda: rows("CREATE (:City {name: 5})"), "typed string violation")


@probe
def constraints():
    graph(
        "CREATE CONSTRAINT ON (p:P) ASSERT p.id IS UNIQUE",
        "CREATE CONSTRAINT ON (p:P) ASSERT EXISTS (p.id)",
        "CREATE (:P {id: 1})",
    )
    refused(lambda: rows("CREATE (:P {id: 1})"), "unique constraint")
    refused(lambda: rows("CREATE (:P {x: 1})"), "existence constraint")


@probe
def nested_values():
    graph("CREATE (:A {list: [1, [2, 3]], map: {x: {y: [1]}}})")
    assert rows("MATCH (a:A) RETURN a.list, a.map") == [[[1, [2, 3]], {"x": {"y": [1]}}]]


@probe
def temporal_spatial():
    graph("CREATE (:A {d: date('2026-12-27'), p: point({latitude: 32, longitude: 34})})")
    query = "MATCH (a:A) RETURN a.d.year, point.distance(a.p, point({latitude: 33, longitude: 34}))"
    year, meters = rows(query)[0]
    assert year == 2026 and 110_000 < meters < 112_500


@probe
def opencypher():
    graph("UNWIND range(1, 4) AS i MERGE (:N {id: i})", "MATCH (n:N {id: 4}) DELETE n")
    query = "MATCH (n:N) WITH n ORDER BY n.id DESC RETURN collect(n.id), sum(n.id)"
    assert rows(query) == [[[3, 2, 1], 6]]


CHAIN = (
    "UNWIND range(1, 5) AS i CREATE (:N {id: i})",
    "MATCH (a:N), (b:N) WHERE b.id = a.id + 1 CREATE (a)-[:R]->(b)",
)


@probe
def variable_length_paths():
    graph(*CHAIN)
    query = "MATCH (:N {id: 1})-[:R*1..3]->(b) RETURN b.id ORDER BY b.id"
    assert rows(query) == [[2], [3], [4]]


@probe
def shortest_paths():
    graph(*CHAIN)
    query = "MATCH p = (:N {id: 1})-[:R *BFS]->(:N {id: 5}) RETURN size(relationships(p))"
    assert rows(query) == [[4]]
    # The direct road is longer than the detour.
    graph(
        "CREATE (a:N {id: 1})-[:R {km: 10}]->(b:N {id: 2}),"
        " (a)-[:R {km: 1}]->(:N {id: 3})-[:R {km: 1}]->(b)"
    )
    query = (
        "MATCH p = (:N {id: 1})-[:R *WSHORTEST (r, n | r.km) total]->(:N {id: 2})"
        " RETURN size(relationships(p)), total"
    )
    assert rows(query) == [[2, 2]]


@probe
def user_functions():
    module = (
        "import mgp\n\n\n@mgp.function\ndef twice(ctx: mgp.FuncCtx, x: int):\n    return x * 2\n"
    )
    path = "/usr/lib/memgraph/query_modules/probe_module.py"
    write = ["docker", "exec", "-i", "-u", "root", server_id, "tee", path]
    subprocess.run(write, input=module, check=True, capture_output=True, text=True)
    rows("CALL mg.load_all()")
    assert rows("RETURN probe_module.twice(21)") == [[42]]


VECTORS = (
    "CREATE VECTOR INDEX near ON :D(v) WITH CONFIG {'dimension': 2, 'capacity': 100}",
    "CREATE (:D {id: 1, v: [1.0, 0.0]})-[:R]->(:X {name: 'near'}),"
    " (:D {id: 2, v: [0.0, 9.0]})-[:R]->(:X {name: 'far'})",
)
NEAREST = "CALL vector_search.search('near', 1, [1.0, 0.1]) YIELD node "


@probe
def graph_algorithms():
    # The standard image has these without the MAGE library.
    graph(
        "CREATE (a:N {id: 1})-[:R]->(b:N {id: 2})-[:R]->(a), (b)-[:R]->(:N {id: 3}), (:N {id: 4})"
    )
    ranks = "CALL nxalg.pagerank() YIELD node, rank RETURN node.id ORDER BY rank DESC LIMIT 1"
    assert rows(ranks) == [[2]]
    between = "CALL nxalg.betweenness_centrality() YIELD node, betweenness"
    assert rows(f"{between} WITH * WHERE betweenness > 0 RETURN node.id") == [[2]]
    parts = "CALL nxalg.strongly_connected_components() YIELD components RETURN size(components)"
    assert rows(parts) == [[3]]


@probe
def vector_index():
    graph(*VECTORS)
    assert rows(NEAREST + "RETURN node.id") == [[1]]


@probe
def graph_vector_queries():
    graph(*VECTORS)
    assert rows(NEAREST + "MATCH (node)-[:R]->(x) RETURN x.name") == [["near"]]


@probe
def full_text_index():
    graph(
        "CREATE TEXT INDEX words ON :D",
        "CREATE (:D {id: 1, t: 'one Graph among many other words'}),"
        " (:D {id: 2, t: 'graph graph graph'}), (:D {id: 3, t: 'cooking'})",
    )
    query = (
        "CALL text_search.search_all('words', 'graph') YIELD node, score"
        " RETURN node.id ORDER BY score DESC"
    )
    wait_until(lambda: rows(query) == [[2], [1]])


@probe
def property_indexes():
    graph("UNWIND range(1, 1000) AS i CREATE (:N {id: i})", "CREATE INDEX ON :N(id)")
    query = "MATCH (n:N) WHERE n.id > 990 RETURN count(n)"
    plan = str(rows("EXPLAIN " + query))
    assert "ScanAllByLabelProperties" in plan, plan
    assert rows(query) == [[10]]


@probe
def query_plans():
    graph("CREATE (:N)")
    assert "ScanAll" in str(rows("EXPLAIN MATCH (n:N) RETURN n"))
    profile = str(rows("PROFILE MATCH (n:N) RETURN n"))
    assert "ScanAll" in profile and " ms" in profile, profile


@probe
def acid():
    graph()
    with db.session() as session:
        transaction = session.begin_transaction()
        transaction.run("CREATE (:T)").consume()
        transaction.run("CREATE (:T)").consume()
        transaction.rollback()
    assert rows("MATCH (t:T) RETURN count(t)") == [[0]]
    with memgraph() as (name, before):
        with before.session() as session:
            transaction = session.begin_transaction()
            transaction.run("CREATE (:T)").consume()
            transaction.run("CREATE (:T)").consume()
            transaction.commit()
        # The log is written for each commit but flushed to disk only now and then.
        query = "SHOW CONFIG"
        settings = {row[0]: row[2] for row in rows(query, before)}
        assert settings["storage_wal_file_flush_every_n_tx"] == "100000", settings
        with killed_and_restarted(name) as after:
            assert rows("MATCH (t:T) RETURN count(t)", after) == [[2]]


@probe
def durability_settings():
    with memgraph("--storage-wal-file-flush-every-n-tx=1") as (_, safe):
        settings = {row[0]: row[2] for row in rows("SHOW CONFIG", safe)}
        assert settings["storage_wal_file_flush_every_n_tx"] == "1"
        rows("CREATE (:N)", safe)
        assert rows("MATCH (n) RETURN count(n)", safe) == [[1]]


@probe
def isolation_level():
    info = dict(rows("SHOW STORAGE INFO"))
    assert info["global_isolation_level"] == "SNAPSHOT_ISOLATION"
    graph("CREATE (:N)")
    with db.session() as session:
        reader = session.begin_transaction()
        count = "MATCH (n:N) RETURN count(n)"
        assert reader.run(count).single()[0] == 1
        rows("CREATE (:N)")
        assert reader.run(count).single()[0] == 1
        reader.commit()
    assert rows(count) == [[2]]


@probe
def concurrent_writers():
    graph("CREATE (:S {id: 1}), (:S {id: 2})")
    change = "MATCH (s:S {id: $id}) SET s.v = $id"
    with db.session() as a, db.session() as b:
        # Both transactions have written before either one commits.
        first, second = a.begin_transaction(), b.begin_transaction()
        first.run(change, id=1).consume()
        second.run(change, id=2).consume()
        first.commit()
        second.commit()
    assert rows("MATCH (s:S) RETURN sum(s.v)") == [[3]]


@probe
def on_disk():
    # The default mode saves to disk, but the whole graph has to fit in memory.
    with memgraph("--memory-limit=200") as (name, small):
        assert dict(rows("SHOW STORAGE INFO", small))["global_storage_mode"] == (
            "IN_MEMORY_TRANSACTIONAL"
        )
        rows("CREATE (:Kept {x: 42})", small)
        with killed_and_restarted(name) as after:
            assert rows("MATCH (k:Kept) RETURN k.x", after) == [[42]]
            big = "UNWIND range(1, 3000000) AS i CREATE (:N {t: 'padding padding padding' + i})"
            refused(lambda: rows(big, after), "memory limit exceeded")


@probe
def in_memory():
    with memgraph() as (name, memory):
        rows("STORAGE MODE IN_MEMORY_ANALYTICAL", memory)
        rows("CREATE (:N)", memory)
        assert rows("MATCH (n) RETURN count(n)", memory) == [[1]]
        with killed_and_restarted(name) as after:
            assert rows("MATCH (n) RETURN count(n)", after) == [[0]]


@probe
def server():
    assert rows("SHOW VERSION") == [[VERSION]]


@probe
def container_image():
    assert VERSION in inside(server_id, "/usr/lib/memgraph/memgraph", "--version")


@probe
def bolt():
    db.verify_connectivity()
    assert rows("UNWIND [1, 2] AS n RETURN sum(n)") == [[3]]


@probe
def command_line():
    text = inside(server_id, "mgconsole", "--output-format=csv", text="RETURN 40 + 2 AS n;\n")
    assert text.split() == ['"n"', '"42"'], text


@probe
def authentication():
    with memgraph() as (name, open_server):
        rows("CREATE USER ada IDENTIFIED BY 'secret-password'", open_server)
        port = published(name)
        with connect(port, auth=("ada", "secret-password")) as ada:
            assert rows("RETURN 1", ada) == [[1]]
        for auth in (("ada", "wrong"), ("", "")):
            with GraphDatabase.driver(f"bolt://127.0.0.1:{port}", auth=auth) as intruder:
                refused(lambda: rows("RETURN 1", intruder), "authentication failure")


@probe
def role_based_access():
    refused(lambda: rows("CREATE ROLE reviewer"), LICENCE)
    refused(lambda: rows("GRANT MATCH TO reviewer"), LICENCE)


@probe
def metrics():
    refused(lambda: rows("SHOW METRICS INFO"), LICENCE)


@probe
def encryption_at_rest():
    # A stored value can be read straight out of the data files.
    graph("CREATE (:Secret {v: 'probe-marker-text'})")
    rows("CREATE SNAPSHOT")
    found = inside(server_id, "grep", "-r", "-a", "-l", "probe-marker-text", "/var/lib/memgraph")
    assert "snapshots" in found, found


@probe
def audit_log():
    # The switch is accepted without a licence, but nothing gets recorded.
    with memgraph("--audit-enabled=true", "--audit-buffer-flush-interval-ms=100") as (name, on):
        rows("CREATE (:Audited)", on)
        written = "sleep 2; wc -c < /var/lib/memgraph/audit/audit.log"
        assert inside(name, "sh", "-c", written).strip() == "0"


@probe
def slow_query_log():
    with memgraph("--log-min-duration-ms=0", "--also-log-to-stderr") as (name, logging):
        rows("RETURN 'slow-query-marker'", logging)

        def logged() -> bool:
            done = subprocess.run(["docker", "logs", name], capture_output=True, text=True)
            return any(
                "[slow-query]" in line and "slow-query-marker" in line
                for line in (done.stdout + done.stderr).splitlines()
            )

        wait_until(logged)
    # Off by default.
    assert {row[0]: row[2] for row in rows("SHOW CONFIG")}["log_min_duration_ms"] == "-1"


@probe
def bulk_import():
    graph()
    inside(server_id, "tee", "/tmp/people.csv", text="id,name\n1,Ada\n2,Bo\n")
    inside(server_id, "tee", "/tmp/knows.csv", text="a,b\n1,2\n")
    rows("LOAD CSV FROM '/tmp/people.csv' WITH HEADER AS r CREATE (:P {id: r.id, name: r.name})")
    rows(
        "LOAD CSV FROM '/tmp/knows.csv' WITH HEADER AS r"
        " MATCH (a:P {id: r.a}), (b:P {id: r.b}) CREATE (a)-[:KNOWS]->(b)"
    )
    assert rows("MATCH (a:P)-[:KNOWS]->(b:P) RETURN a.name, b.name") == [["Ada", "Bo"]]


@probe
def export():
    graph("CREATE (:City {name: 'Malmö'})-[:IN]->(:Country {name: 'Sweden'})")
    statements = [row[0] for row in rows("DUMP DATABASE")]
    graph()
    for statement in statements:
        rows(statement)
    assert rows("MATCH (a:City)-[:IN]->(b:Country) RETURN a.name, b.name") == [["Malmö", "Sweden"]]


@probe
def online_backup():
    graph()
    stop, written = threading.Event(), [0]

    def write():
        while not stop.is_set():
            rows("CREATE (:W {i: $i})", i=written[0])
            written[0] += 1

    writer = threading.Thread(target=write)
    writer.start()
    try:
        wait_until(lambda: written[0] > 50)
        before = written[0]
        [snapshot] = rows("CREATE SNAPSHOT")[0]
        wait_until(lambda: written[0] > before + 10)
    finally:
        stop.set()
        writer.join()
    # The snapshot restores every write up to one moment, and nothing after it.
    with tempfile.TemporaryDirectory() as folder, memgraph() as (name, restored):
        copy = Path(folder) / "snapshot"
        for source, target in ((f"{server_id}:{snapshot}", copy), (copy, f"{name}:/tmp/snapshot")):
            subprocess.run(["docker", "cp", source, target], check=True, capture_output=True)
        # The copy belongs to root, and the server does not run as root.
        readable = ["docker", "exec", "-u", "root", name, "chmod", "644", "/tmp/snapshot"]
        subprocess.run(readable, check=True, capture_output=True)
        rows("RECOVER SNAPSHOT '/tmp/snapshot' FORCE", restored)
        count, last = rows("MATCH (w:W) RETURN count(w), max(w.i)", restored)[0]
        assert before <= count < written[0] and last == count - 1, (before, count, written[0])


@probe
def change_stream():
    # Triggers run inside the server. No procedure hands changes to an application.
    graph()
    rows("CREATE TRIGGER seen ON () CREATE AFTER COMMIT EXECUTE CREATE (:Seen)")
    try:
        rows("CREATE (:Watched)")
        wait_until(lambda: rows("MATCH (s:Seen) RETURN count(s)") == [[1]])
    finally:
        rows("DROP TRIGGER seen")
    names = [row[0] for row in rows("CALL mg.procedures() YIELD name RETURN name")]
    assert not [name for name in names if "cdc" in name or "change" in name], names


@probe
def encryption_in_transit():
    script = (
        "openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=localhost"
        " -keyout /tmp/key.pem -out /tmp/cert.pem 2>/dev/null &&"
        f" exec /usr/lib/memgraph/memgraph {QUIET}"
        " --bolt-cert-file=/tmp/cert.pem --bolt-key-file=/tmp/key.pem"
    )
    with container(IMAGE, 7687, "--entrypoint", "bash", command=("-c", script)) as (_, port):
        with connect(port, "bolt+ssc") as secure:
            assert secure.get_server_info().address[1] == port
            assert rows("RETURN 1", secure) == [[1]]
        with GraphDatabase.driver(f"bolt://127.0.0.1:{port}", auth=("", "")) as plain:
            refused(lambda: rows("RETURN 1", plain), "connection")


if __name__ == "__main__":
    with memgraph() as (server_id, db):
        main("Memgraph", VERSION)
