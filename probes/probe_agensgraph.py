# /// script
# requires-python = ">=3.12"
# dependencies = ["psycopg[binary]==3.3.11"]
# ///
"""Confirms AgensGraph features by running them. Needs Docker: uv run probes/probe_agensgraph.py"""

import contextlib
import itertools
import subprocess

import psycopg
from common import container, main, probe, refused, wait_until

VERSION = "2.18.6.1"
IMAGE = (
    f"skaiworldwide/agensgraph:v{VERSION}-bookworm"
    "@sha256:2a227580d0d4c1a764ba3efb45b996fd10edf3d1bcfb2399e417fc8a343c98f0"
)
PASSWORD = ("-e", "POSTGRES_PASSWORD=secret")
SERVER = ("postgres", "-c", "wal_level=logical")
names = (f"probe{i}" for i in itertools.count())
db: psycopg.Connection
box: str  # the id of the main container
port: int


def connect(at: int | None = None, graph_path: str = "", **options) -> psycopg.Connection:
    login = {"user": "agens", "password": "secret", "dbname": "postgres"} | options

    def open_one() -> psycopg.Connection:
        return psycopg.connect(host="127.0.0.1", port=at or port, autocommit=True, **login)

    wait_until(lambda: open_one().close() is None, 60)
    new = open_one()
    if graph_path:
        new.execute(f"SET graph_path = {graph_path}")
    return new


def sql(query: str, on: psycopg.Connection | None = None) -> list[tuple]:
    done = (on or db).execute(query)
    return done.fetchall() if done.description else []


def values(query: str, on: psycopg.Connection | None = None) -> list:
    """The first column of every row. Properties arrive as Python values."""
    return [row[0] for row in sql(query, on)]


def graph(*setup: str) -> str:
    """A new graph, made current, after running the setup queries."""
    name = next(names)
    sql(f"CREATE GRAPH {name}")
    sql(f"SET graph_path = {name}")
    for query in setup:
        sql(query)
    return name


def inside(*command: str, user: str = "agens") -> str:
    """Runs a command in the main container."""
    run = ["docker", "exec", "-u", user, box, *command]
    done = subprocess.run(run, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr or done.stdout
    return done.stdout


def psql(at: int, database: str, *queries: str) -> str:
    """Runs queries with the command-line client inside the container."""
    options = [part for query in queries for part in ("-c", query)]
    where = ["-h", "/tmp", "-p", str(at), "-U", "agens", "-d", database]
    return inside("psql", *where, "-v", "ON_ERROR_STOP=1", "-qAt", *options).strip()


def plan(query: str) -> str:
    return "\n".join(values(f"EXPLAIN {query}"))


@probe
def property_graph():
    graph("CREATE (:a {x: 1})-[:r {y: 2}]->(:b)")
    query = "MATCH (a:a)-[e:r]->(b:b) RETURN [a.x, e.y, label(a), type(e)]"
    assert values(query) == [[1, 2, "a", "r"]]


@probe
def typed_schema():
    graph("CREATE (:film {year: 2014})")
    sql("ALTER VLABEL film ADD COLUMN year int GENERATED")
    assert values("MATCH (f:film) WHERE f.year > 2010 RETURN pg_typeof(f.year)::text") == [
        "integer"
    ]
    refused(lambda: sql("CREATE (:film {year: 'unknown'})"), 'property "year" holds a string')
    assert values("MATCH (f:film) RETURN count(*)") == [1]


@probe
def constraints():
    graph("CREATE VLABEL p", "CREATE (:p {id: 1, age: 2})")
    sql("CREATE CONSTRAINT ON p ASSERT id IS UNIQUE")
    sql("CREATE CONSTRAINT ON p ASSERT age IS NOT NULL")
    refused(lambda: sql("CREATE (:p {id: 1, age: 3})"), "violates exclusion constraint")
    refused(lambda: sql("CREATE (:p {id: 2})"), "violates check constraint")


@probe
def nested_values():
    graph("CREATE (:a {list: [1, [2, 3]], map: {a: {b: 4}}})")
    assert values("MATCH (a:a) RETURN [a.list[1][0], a.map.a.b]") == [[2, 4]]


@probe
def temporal_spatial():
    graph("CREATE (:a {d: '2026-12-27', x: 1, y: 2})")
    # The properties are JSON. A cast gives them a PostgreSQL type.
    query = "MATCH (a:a) RETURN [pg_typeof(a.d::date)::text, a.d::date - '2026-12-01'::date]"
    assert values(query) == [["date", 26]]
    assert values("MATCH (a:a) RETURN point(a.x::int, a.y::int) <-> point(4, 6)") == [5.0]


@probe
def opencypher():
    graph("UNWIND [1, 2, 3, 4] AS i MERGE (:n {id: i})", "MATCH (n:n {id: 4}) DELETE n")
    sql("MATCH (n:n {id: 1}) SET n.seen = true")
    query = "MATCH (n:n) WITH n ORDER BY n.id DESC RETURN [collect(n.id), sum(n.id), count(n.seen)]"
    assert values(query) == [[[3, 2, 1], 6, 1]]
    refused(lambda: sql("MATCH (n:n&!m) RETURN n"), "syntax error")


@probe
def gql():
    graph("INSERT (:n {id: 1})-[:r]->(:n {id: 2})")
    query = "FOR x IN [1, 2] MATCH (n:n) FILTER n.id = x LET y = n.id * 10 RETURN y ORDER BY y"
    assert values(query) == [10, 20]
    refused(lambda: sql("SESSION SET GRAPH probe"), 'syntax error at or near "SESSION"')
    refused(lambda: sql("MATCH ANY SHORTEST (a)-[]->{1,}(b) RETURN a"), 'at or near "ANY"')


@probe
def other_languages():
    graph("UNWIND [1, 2, 3] AS i CREATE (:n {id: i})")
    query = (
        "SELECT count(*), max(id::int) FROM (MATCH (n:n) RETURN n.id AS id) AS q WHERE id::int > 1"
    )
    assert sql(query) == [(2, 3)]


CHAIN = (
    "UNWIND [1, 2, 3, 4, 5] AS i CREATE (:n {id: i})",
    "MATCH (a:n), (b:n) WHERE b.id::int = a.id::int + 1 CREATE (a)-[:r]->(b)",
)


@probe
def variable_length_paths():
    graph(*CHAIN)
    assert values("MATCH (:n {id: 1})-[:r*1..3]->(b) RETURN b.id ORDER BY b.id") == [2, 3, 4]


@probe
def shortest_paths():
    # The direct road is longer than the detour.
    graph(
        "CREATE (a:n {id: 1})-[:r {km: 10}]->(b:n {id: 2}),"
        " (a)-[:r {km: 1}]->(:n {id: 3})-[:r {km: 1}]->(b)"
    )
    ends = "(a:n {id: 1}), (b:n {id: 2})"
    query = f"MATCH {ends}, p = shortestpath((a)-[:r*]->(b)) RETURN length(p)"
    assert values(query) == [1]
    query = (
        f"MATCH {ends} MATCH (p, total) = dijkstra((a)-[e:r]->(b), e.km) RETURN [length(p), total]"
    )
    assert values(query) == [[2, 2]]


@probe
def user_functions():
    sql("CREATE OR REPLACE FUNCTION twice(int) RETURNS int LANGUAGE sql AS 'SELECT $1 * 2'")
    graph()
    assert values("RETURN twice(21)") == [42]


@probe
def graph_algorithms():
    graph("CREATE (:n)-[:r]->(:n)")
    for name in ("pagerank", "connected_components", "louvain"):
        refused(
            lambda name=name: sql(f"MATCH (n) RETURN {name}(n)"),
            f"function {name}(vertex) does not",
        )
    assert values("SELECT extname FROM pg_extension") == ["plpgsql"]


@probe
def full_text_index():
    g = graph(
        "CREATE (:d {id: 1, t: 'a long text that mentions a graph once among many other words'}),"
        " (:d {id: 2, t: 'graph databases store a graph'}), (:d {id: 3, t: 'cooking'})"
    )
    words = "to_tsvector('english', properties->>'t')"
    sql(f"CREATE INDEX {g}_text ON {g}.d USING gin ({words})")
    query = (
        f"SELECT properties->>'id' FROM {g}.d, plainto_tsquery('english', 'graphs') q"
        f" WHERE {words} @@ q ORDER BY ts_rank({words}, q) DESC"
    )
    with db.transaction():
        sql("SET LOCAL enable_seqscan = off")
        assert f"{g}_text" in plan(query)
        assert values(query) == ["2", "1"]


@probe
def property_indexes():
    g = graph("UNWIND range(1, 1000) AS i CREATE (:n {id: i})")
    sql("CREATE PROPERTY INDEX by_id ON n (id)")
    sql(f"ANALYZE {g}.n")
    query = "MATCH (n:n) WHERE n.id > 990 RETURN count(*)"
    assert "by_id" in plan(query)
    assert values(query) == [10]


@probe
def query_plans():
    graph("CREATE (:n)")
    assert "Seq Scan on n" in plan("MATCH (n:n) RETURN n")
    assert "actual time" in plan("(ANALYZE) MATCH (n:n) RETURN n")


@probe
def acid():
    g = graph("CREATE VLABEL t", "CREATE TABLE IF NOT EXISTS ledger (id int)")
    with db.transaction(force_rollback=True):
        sql("CREATE (:t)")
        sql("INSERT INTO ledger VALUES (1)")
    assert values("MATCH (t:t) RETURN count(*)") + values("SELECT count(*) FROM ledger") == [0, 0]
    with db.transaction():
        sql("CREATE (:t)")
        sql("INSERT INTO ledger VALUES (1)")
    with connect(graph_path=g) as other:
        assert values("MATCH (t:t) RETURN count(*)", other) == [1]
        assert values("SELECT count(*) FROM ledger", other) == [1]


@probe
def isolation_level():
    g = graph("CREATE (:n)")
    with connect(graph_path=g) as first, connect(graph_path=g) as second:
        for one in (first, second):
            sql("BEGIN ISOLATION LEVEL SERIALIZABLE", one)
            assert values("MATCH (n:n) RETURN count(*)", one) == [1]
        for one in (first, second):
            sql("CREATE (:n)", one)
        sql("COMMIT", first)
        refused(lambda: sql("COMMIT", second), "could not serialize access")


@probe
def concurrent_writers():
    g = graph("CREATE (:n {id: 0})")
    with connect(graph_path=g) as first, connect(graph_path=g) as second:
        for number, one in enumerate((first, second), 1):
            sql("BEGIN", one)
            sql("SET LOCAL lock_timeout = '2s'", one)
            sql(f"CREATE (:n {{id: {number}}})", one)
        sql("COMMIT", second)
        sql("COMMIT", first)
    assert values("MATCH (n:n) RETURN count(*)") == [3]


@probe
def durability_settings():
    for setting in ("on", "off"):
        sql(f"SET synchronous_commit = {setting}")
        assert sql("SHOW synchronous_commit") == [(setting,)]
        graph("CREATE (:n)")
    sql("RESET synchronous_commit")


@probe
def on_disk():
    with container(IMAGE, 5432, *PASSWORD, command=SERVER) as (name, first):
        with connect(first) as before:
            sql("CREATE GRAPH kept", before)
            sql("SET graph_path = kept", before)
            sql("CREATE (:n {id: 7})", before)
            assert values("SELECT pg_relation_filepath('kept.n')", before)[0]
        subprocess.run(["docker", "restart", name], check=True, capture_output=True)
        listing = ["docker", "port", name, "5432"]
        found = subprocess.run(listing, check=True, capture_output=True, text=True).stdout
        with connect(int(found.split()[0].rsplit(":", 1)[1]), "kept") as after:
            assert values("MATCH (n:n) RETURN n.id", after) == [7]


@probe
def server():
    assert values("SELECT version()")[0].count(f"(AgensGraph {VERSION})") == 1
    assert values("SELECT inet_server_port()") == [5432]


@probe
def container_image():
    assert sql("SELECT 1") == [(1,)]  # every probe here runs in the published image


@probe
def authentication():
    refused(
        lambda: psycopg.connect(
            host="127.0.0.1", port=port, user="agens", password="wrong", dbname="postgres"
        ),
        "password authentication failed",
    )


@probe
def role_based_access():
    other, g = graph("CREATE (:n)"), graph("CREATE (:n)")
    sql("CREATE ROLE reader LOGIN PASSWORD 'pw'")
    sql(f"GRANT USAGE ON SCHEMA {g} TO reader")
    sql(f"GRANT SELECT ON ALL TABLES IN SCHEMA {g} TO reader")
    with connect(graph_path=g, user="reader", password="pw") as reader:
        assert values("MATCH (n) RETURN count(*)", reader) == [1]
        refused(lambda: sql("CREATE (:n)", reader), "permission denied")
        sql(f"SET graph_path = {other}", reader)
        refused(lambda: sql("MATCH (n) RETURN n", reader), "permission denied")


@probe
def encryption_in_transit():
    inside(
        "sh", "-c",
        'cd "$PGDATA" && openssl req -new -x509 -days 1 -nodes -subj /CN=localhost'
        " -keyout server.key -out server.crt 2>/dev/null && chmod 600 server.key",
    )  # fmt: skip
    sql("ALTER SYSTEM SET ssl = on")
    sql("SELECT pg_reload_conf()")
    query = "SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()"

    def encrypted() -> bool:
        with connect(sslmode="require") as secure:
            return sql(query, secure) == [(True,)]

    wait_until(encrypted)


@probe
def encryption_at_rest():
    # What is written is readable as it is in the data files.
    graph("CREATE (:n {secret: 'plainly-readable-marker'})")
    sql("CHECKPOINT")
    found = inside("sh", "-c", 'grep -rl plainly-readable-marker "$PGDATA/base"')
    assert found.strip()
    refused(lambda: sql("SHOW data_encryption"), "unrecognized configuration parameter")


@probe
def bulk_import():
    g = graph("CREATE VLABEL city")
    with db.cursor().copy(f"COPY {g}.city (properties) FROM STDIN") as copy:
        copy.write('{"name": "Haifa"}\n{"name": "Eilat"}\n')
    assert values("MATCH (c:city) RETURN c.name ORDER BY c.name") == ["Eilat", "Haifa"]
    sql("CREATE TABLE IF NOT EXISTS towns (name text)")
    sql("INSERT INTO towns VALUES ('Akko')")
    sql("LOAD FROM towns AS row CREATE (:town = to_jsonb(row))")
    assert values("MATCH (t:town) RETURN t.name") == ["Akko"]


@probe
def export():
    g = graph("CREATE (:a {name: 'one'})-[:r {w: 2}]->(:b {name: 'two'})")
    local = ("-h", "/tmp", "-U", "agens")
    inside("pg_dump", *local, "-n", g, "-f", "/tmp/graph.sql", "postgres")
    assert f"CREATE GRAPH ONLY {g};" in inside("cat", "/tmp/graph.sql")
    inside("createdb", *local, "restored")
    psql(5432, "restored", "\\i /tmp/graph.sql")
    query = "MATCH (a:a)-[e:r]->(b:b) RETURN [a.name, e.w, b.name]"
    found = psql(5432, "restored", f"SET graph_path = {g}", query)
    assert found == '["one", 2, "two"]', found


@probe
def command_line():
    g = graph("CREATE (:n {id: 42})")
    options = ("-h", "/tmp", "-U", "agens", "-d", "postgres", "-qAt")
    queries = ("-c", f"SET graph_path = {g}", "-c", "MATCH (n:n) RETURN n.id")
    assert inside("agens", *options, *queries).strip() == "42"


@probe
def online_backup():
    g = graph("CREATE (:seed)")
    # pg_basebackup copies the running server while this connection keeps writing.
    copy = "/tmp/backup"
    run = ["docker", "exec", "-u", "agens", box, "pg_basebackup", "-D", copy]
    backup = subprocess.Popen([*run, "-h", "/tmp", "-U", "agens", "-c", "fast"])
    written = 0
    while backup.poll() is None:
        sql("CREATE (:w)")
        written += 1
    assert backup.returncode == 0 and written > 0
    inside("pg_verifybackup", copy)
    inside("pg_ctl", "-D", copy, "-o", "-p 5434 -k /tmp", "-l", "/tmp/backup.log", "-w", "start")
    try:
        assert psql(5434, "postgres", f"SELECT count(*) FROM {g}.seed") == "1"
    finally:
        inside("pg_ctl", "-D", copy, "-w", "stop")


@probe
def read_replicas():
    g = graph("CREATE (:seed)")
    copy = "/tmp/standby"
    inside("pg_basebackup", "-D", copy, "-h", "/tmp", "-U", "agens", "-R", "-c", "fast")
    inside("pg_ctl", "-D", copy, "-o", "-p 5433 -k /tmp", "-l", "/tmp/standby.log", "-w", "start")

    def standby(query: str) -> str:
        return psql(5433, "postgres", f"SET graph_path = {g}", query)

    try:
        sql("CREATE (:later {id: 5})")
        wait_until(lambda: standby("MATCH (n:later) RETURN n.id") == "5")
        refused(lambda: standby("CREATE (:seed)"), "read-only transaction")
    finally:
        inside("pg_ctl", "-D", copy, "-w", "stop")


@probe
def change_stream():
    g = graph("CREATE (:n {id: 1})")
    sql("SELECT pg_create_logical_replication_slot('changes', 'test_decoding')")
    try:
        sql("CREATE (:n {id: 2})")
        changes = values("SELECT data FROM pg_logical_slot_get_changes('changes', NULL, NULL)")
        assert any(f"table {g}.n: INSERT" in line and '"id": 2' in line for line in changes)
    finally:
        sql("SELECT pg_drop_replication_slot('changes')")


@probe
def metrics():
    graph("CREATE VLABEL n")
    query = "SELECT tup_inserted FROM pg_stat_database WHERE datname = 'postgres'"
    before = values(query)[0]
    sql("UNWIND range(1, 100) AS i CREATE (:n)")
    sql("SELECT pg_stat_force_next_flush()")
    wait_until(lambda: values(query)[0] >= before + 100)


@probe
def slow_query_log():
    graph()
    query = "UNWIND range(1, 200000) AS i WITH i WHERE i % 7 = 0 RETURN count(*) AS slow_one"
    sql("SET log_min_duration_statement = 1")
    try:
        sql(query)
    finally:
        sql("RESET log_min_duration_statement")

    def logged() -> bool:
        logs = subprocess.run(["docker", "logs", box], capture_output=True, text=True).stderr
        return any("duration:" in line and query in line for line in logs.splitlines())

    wait_until(logged)


if __name__ == "__main__":
    with container(IMAGE, 5432, *PASSWORD, command=SERVER) as (box, port):
        with contextlib.closing(connect()) as db:
            main("AgensGraph", VERSION)
