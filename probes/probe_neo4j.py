# /// script
# requires-python = ">=3.12"
# dependencies = ["neo4j==6.4.1"]
# ///
"""Confirms Neo4j Community features by running them. Needs Docker: uv run probes/probe_neo4j.py"""

import base64
import json
import subprocess
import urllib.request

from common import container, main, probe, refused, wait_until
from neo4j import Driver, GraphDatabase

VERSION = "2026.11.0"
IMAGE = f"neo4j:{VERSION}"
PASSWORD = "probe-password"
OPTIONS = (
    "-e", f"NEO4J_AUTH=neo4j/{PASSWORD}",
    "-e", "NEO4J_server_memory_heap_initial__size=512m",
    "-e", "NEO4J_server_memory_heap_max__size=512m",
    "-e", "NEO4J_server_memory_pagecache_size=128m",
    "-e", "NEO4J_dbms_usage__report_enabled=false",
    # Several probes sign in with a wrong password on purpose.
    "-e", "NEO4J_dbms_security_auth__max__failed__attempts=0",
    "-e", "NEO4J_client_allow__telemetry=false",
    # APOC Core ships inside the image; this copies it into the plugins folder.
    "-e", 'NEO4J_PLUGINS=["apoc"]',
    "-e", "NEO4J_apoc_trigger_enabled=true",
    "-e", "NEO4J_apoc_trigger_refresh=1000",
    "-p", "127.0.0.1::7474",
)  # fmt: skip
db: Driver
server_id: str
http_port: int


def published(name: str, port: int) -> int:
    listing = ["docker", "port", name, str(port)]
    text = subprocess.run(listing, check=True, capture_output=True, text=True).stdout
    return int(text.split()[0].rsplit(":", 1)[1])


def connect(port: int, password: str = PASSWORD) -> Driver:
    address, auth = f"bolt://127.0.0.1:{port}", ("neo4j", password)

    def ready() -> bool:
        with GraphDatabase.driver(address, auth=auth) as driver:
            driver.verify_connectivity()
        return True

    wait_until(ready, 120)
    return GraphDatabase.driver(address, auth=auth, notifications_min_severity="OFF")


def rows(query: str, on: Driver | None = None) -> list[list]:
    return [record.values() for record in (on or db).execute_query(query).records]


def graph(*setup: str) -> None:
    """Empties the only database Community Edition has, then runs the setup queries."""
    for [kind, name] in rows("SHOW CONSTRAINTS YIELD name RETURN 'CONSTRAINT', name") + rows(
        "SHOW INDEXES YIELD name, type, owningConstraint"
        " WHERE type <> 'LOOKUP' AND owningConstraint IS NULL RETURN 'INDEX', name"
    ):
        rows(f"DROP {kind} {name}")
    rows("MATCH (n) DETACH DELETE n")
    for query in setup:
        rows(query)


def inside(*command: str) -> subprocess.CompletedProcess:
    run = ["docker", "exec", server_id, *command]
    return subprocess.run(run, capture_output=True, text=True)


def restarted(write: str, read: str) -> list[list]:
    """Writes, kills the server without a clean shutdown, and reads after it starts again."""
    with container(IMAGE, 7687, *OPTIONS) as (name, port):
        with connect(port) as before:
            rows(write, before)
        restart = ["docker", "restart", "--signal", "KILL", name]
        subprocess.run(restart, check=True, capture_output=True)
        with connect(published(name, 7687)) as after:
            return rows(read, after)


ENTERPRISE = "not supported in community edition"
PAID = "Enterprise Edition"  # how refused constraints word it


@probe
def property_graph():
    graph("CREATE (:A {x: 1})-[:R {y: 2}]->(:B)")
    assert rows("MATCH (a:A)-[r:R]->(:B) RETURN a.x, r.y") == [[1, 2]]


@probe
def typed_schema():
    graph()
    refused(lambda: rows("CREATE CONSTRAINT FOR (n:A) REQUIRE n.x IS :: STRING"), PAID)
    refused(lambda: rows("ALTER CURRENT GRAPH TYPE SET {(:City => {name :: STRING})}"), ENTERPRISE)


@probe
def constraints():
    graph("CREATE CONSTRAINT FOR (p:P) REQUIRE p.id IS UNIQUE", "CREATE (:P {id: 1})")
    refused(lambda: rows("CREATE (:P {id: 1})"), "already exists")
    refused(lambda: rows("CREATE CONSTRAINT FOR (p:P) REQUIRE p.x IS NOT NULL"), PAID)
    refused(lambda: rows("CREATE CONSTRAINT FOR (p:P) REQUIRE p.k IS NODE KEY"), PAID)


@probe
def nested_values():
    graph("CREATE (:A {list: [1, 2]})")
    assert rows("MATCH (a:A) RETURN a.list") == [[[1, 2]]]
    refused(lambda: rows("CREATE (:A {list: [1, [2, 3]]})"), "containing collections")
    refused(lambda: rows("CREATE (:A {list: [1, 'two']})"), "subset of Cypher types")
    refused(lambda: rows("CREATE (:A {map: {x: 1}})"), "map")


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


@probe
def gql():
    # INSERT, path selectors and quantified paths come from GQL.
    graph("INSERT (:N {id: 1})-[:R]->(:N {id: 2})")
    assert rows("MATCH ANY SHORTEST (a:N {id: 1})-[:R]->{1,3}(b) RETURN b.id") == [[2]]
    # GQL's session commands are not there.
    refused(lambda: rows("SESSION CLOSE"), "invalid input")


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
    query = "MATCH p = SHORTEST 1 (:N {id: 1})-[:R]->+(:N {id: 5}) RETURN length(p)"
    assert rows(query) == [[4]]


@probe
def graph_algorithms():
    # Without Graph Data Science there are only APOC's path finding procedures.
    found = rows(
        "SHOW PROCEDURES YIELD name WHERE name STARTS WITH 'gds.'"
        " OR toLower(name) CONTAINS 'pagerank' OR name CONTAINS '.algo.' RETURN name"
    )
    paths = {"aStar", "aStarConfig", "allSimplePaths", "cover", "dijkstra"}
    assert {name for [name] in found} == {f"apoc.algo.{p}" for p in paths}, found


VECTORS = (
    "CREATE VECTOR INDEX near FOR (d:D) ON (d.v) OPTIONS {indexConfig:"
    " {`vector.dimensions`: 2, `vector.similarity_function`: 'euclidean'}}",
    "CREATE (:D {id: 1, v: [1.0, 0.0]})-[:R]->(:X {name: 'near'}),"
    " (:D {id: 2, v: [0.0, 9.0]})-[:R]->(:X {name: 'far'})",
    "CALL db.awaitIndexes(60)",
)
NEAREST = "CALL db.index.vector.queryNodes('near', 1, [1.0, 0.1]) YIELD node "


@probe
def vector_index():
    graph(*VECTORS)
    wait_until(lambda: rows(NEAREST + "RETURN node.id") == [[1]])


@probe
def graph_vector_queries():
    graph(*VECTORS)
    wait_until(lambda: rows(NEAREST + "MATCH (node)-[:R]->(x) RETURN x.name") == [["near"]])


@probe
def full_text_index():
    graph(
        "CREATE FULLTEXT INDEX words FOR (d:D) ON EACH [d.t]",
        "CREATE (:D {id: 1, t: 'one Graph among many other words'}),"
        " (:D {id: 2, t: 'graph databases store a graph'}), (:D {id: 3, t: 'cooking'})",
        "CALL db.awaitIndexes(60)",
    )
    query = (
        "CALL db.index.fulltext.queryNodes('words', 'graph') YIELD node, score"
        " RETURN node.id ORDER BY score DESC"
    )
    wait_until(lambda: rows(query) == [[2], [1]])


@probe
def property_indexes():
    graph(
        "UNWIND range(1, 1000) AS i CREATE (:N {id: i})",
        "CREATE INDEX FOR (n:N) ON (n.id)",
        "CALL db.awaitIndexes(60)",
    )
    query = "MATCH (n:N) WHERE n.id > 990 RETURN count(n)"
    plan = db.execute_query("EXPLAIN " + query).summary.plan
    assert "NodeIndexSeekByRange" in str(plan), plan
    assert rows(query) == [[10]]


@probe
def query_plans():
    graph("CREATE (:N)")
    plan = db.execute_query("EXPLAIN MATCH (n:N) RETURN n").summary.plan
    assert "NodeByLabelScan" in str(plan), plan
    profile = db.execute_query("PROFILE MATCH (n:N) RETURN n").summary.profile
    assert "NodeByLabelScan" in str(profile) and "dbHits" in str(profile), profile


@probe
def acid():
    graph()
    with db.session() as session:
        transaction = session.begin_transaction()
        transaction.run("CREATE (:T)").consume()
        transaction.run("CREATE (:T)").consume()
        transaction.rollback()
        assert rows("MATCH (t:T) RETURN count(t)") == [[0]]
        transaction = session.begin_transaction()
        transaction.run("CREATE (:T)").consume()
        transaction.run("CREATE (:T)").consume()
        transaction.commit()
    assert restarted("CREATE (:T), (:T)", "MATCH (t:T) RETURN count(t)") == [[2]]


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
    assert restarted("CREATE (:Kept {x: 42})", "MATCH (k:Kept) RETURN k.x") == [[42]]


@probe
def server():
    components = (
        "CALL dbms.components() YIELD name, versions, edition"
        " WHERE name = 'Neo4j Kernel' RETURN versions[0], edition"
    )
    found = rows(components)
    assert found == [[VERSION, "community"]], found


@probe
def container_image():
    assert VERSION in inside("neo4j", "--version").stdout  # the official image


@probe
def bolt():
    db.verify_connectivity()
    assert rows("UNWIND [1, 2] AS n RETURN sum(n)") == [[3]]


@probe
def authentication():
    port = db.get_server_info().address[1]
    with GraphDatabase.driver(f"bolt://127.0.0.1:{port}", auth=("neo4j", "wrong-password")) as no:
        refused(lambda: no.execute_query("RETURN 1"), "unauthorized")


@probe
def role_based_access():
    refused(lambda: rows("CREATE ROLE reviewer"), ENTERPRISE)
    refused(lambda: rows("DENY READ {x} ON GRAPH * NODES A TO PUBLIC"), ENTERPRISE)


@probe
def http_api():
    token = base64.b64encode(f"neo4j:{PASSWORD}".encode()).decode()
    request = urllib.request.Request(
        f"http://127.0.0.1:{http_port}/db/neo4j/query/v2",
        json.dumps({"statement": "RETURN 40 + 2 AS n"}).encode(),
        {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Basic {token}",
        },
    )
    reply = json.load(urllib.request.urlopen(request, timeout=20))
    assert reply["data"]["values"] == [[42]], reply


@probe
def visual_interface():
    page = urllib.request.urlopen(f"http://127.0.0.1:{http_port}/browser/", timeout=20).read()
    assert b"Neo4j Browser" in page


@probe
def command_line():
    done = inside("cypher-shell", "-u", "neo4j", "-p", PASSWORD, "RETURN 40 + 2 AS n")
    assert done.stdout.split() == ["n", "42"], done.stdout + done.stderr


@probe
def export():
    graph("CREATE (:City {name: 'Malmö'})-[:IN]->(:Country)")
    text = rows("CALL apoc.export.csv.all(null, {stream: true}) YIELD data RETURN data")[0][0]
    assert "Malmö" in text and ":Country" in text and '"IN"' in text, text


@probe
def change_stream():
    # APOC triggers run inside the server. Change Data Capture is missing.
    graph()
    trigger = "UNWIND $createdNodes AS n WITH n WHERE n:Watched CREATE (:Seen)"
    install = "CALL apoc.trigger.install('neo4j', 'watch', $trigger, {phase: 'before'})"
    db.execute_query(install, trigger=trigger, database_="system")
    try:
        seen = "MATCH (s:Seen) RETURN count(s) > 0"
        wait_until(lambda: rows("CREATE (:Watched)") == [] and rows(seen) == [[True]])
    finally:
        db.execute_query("CALL apoc.trigger.dropAll('neo4j')", database_="system")
    refused(lambda: rows("CALL db.cdc.current()"), "no procedure with the name")


@probe
def bulk_import():
    script = (
        "printf 'id:ID,name\\n1,Ada\\n2,Bo\\n' > /tmp/people.csv;"
        " printf ':START_ID,:END_ID\\n1,2\\n' > /tmp/knows.csv;"
        f" neo4j-admin dbms set-initial-password {PASSWORD};"
        " neo4j-admin database import full neo4j --overwrite-destination"
        " --nodes=P=/tmp/people.csv --relationships=KNOWS=/tmp/knows.csv && exec neo4j console"
    )
    with container(IMAGE, 7687, *OPTIONS, command=("bash", "-c", script)) as (_, port):
        with connect(port) as loaded:
            query = "MATCH (a:P)-[:KNOWS]->(b:P) RETURN a.name, b.name"
            assert rows(query, loaded) == [["Ada", "Bo"]]


@probe
def online_backup():
    # Community Edition has no backup command, and dump wants a stopped database.
    done = inside("neo4j-admin", "database", "backup", "neo4j")
    assert "Unmatched argument" in done.stderr, done.stdout + done.stderr
    done = inside("neo4j-admin", "database", "dump", "neo4j", "--to-path=/tmp")
    assert "in use" in (done.stdout + done.stderr).lower(), done.stdout + done.stderr


@probe
def metrics():
    # Community Edition has none of the settings that switch metrics on.
    names = "SHOW SETTINGS YIELD name WHERE name STARTS WITH $prefix RETURN count(*)"
    count = lambda prefix: db.execute_query(names, prefix=prefix).records[0][0]  # noqa: E731
    assert count("server.bolt.") > 0 and count("server.metrics.") == 0


@probe
def slow_query_log():
    # Every query is over the default threshold of 0s, yet nothing is written.
    settings = rows("SHOW SETTINGS 'db.logs.query.enabled' YIELD value")
    assert settings == [["VERBOSE"]], settings
    rows("RETURN 'slow-query-marker'")
    assert inside("cat", "/logs/query.log").stdout == ""


@probe
def encryption_at_rest():
    # A stored value can be read straight out of the data files.
    graph("CREATE (:Secret {v: 'Plain Marker, stored as written? Yes: 1234567890!'})")
    found = inside("grep", "-r", "-a", "-l", "Plain Marker, stored as written", "/data")
    assert found.stdout.strip(), found.stderr


@probe
def audit_log():
    # A rejected sign-in leaves no record in the security log.
    done = inside("cypher-shell", "-u", "neo4j", "-p", "wrong-password", "RETURN 1")
    assert done.returncode != 0 and "denied" in done.stderr.lower(), done.stderr
    assert inside("cat", "/logs/security.log").stdout == ""


if __name__ == "__main__":
    with container(IMAGE, 7687, *OPTIONS) as (server_id, main_port):
        http_port = published(server_id, 7474)
        with connect(main_port) as db:
            main("Neo4j", VERSION)
