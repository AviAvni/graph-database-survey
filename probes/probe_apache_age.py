# /// script
# requires-python = ">=3.12"
# dependencies = ["psycopg[binary]==3.3.11"]
# ///
"""Confirms Apache AGE features by running them. Needs Docker: uv run probes/probe_apache_age.py"""

import contextlib
import itertools
import json
import subprocess

import psycopg
from common import container, main, probe, refused, wait_until

VERSION = "1.8.0"
IMAGE = (
    f"apache/age:release_PG18_{VERSION}"
    "@sha256:47a0b054c3663a3e64a25fc0c5a982f1b58348019274b326a691cdf77f78eb58"
)
PASSWORD = ("-e", "POSTGRES_PASSWORD=secret")
SERVER = ("postgres", "-c", "shared_preload_libraries=age", "-c", "wal_level=logical")
names = (f"probe{i}" for i in itertools.count())
db: psycopg.Connection
box: str  # the id of the main container
port: int


def connect(at: int | None = None, **options) -> psycopg.Connection:
    login = {"user": "postgres", "password": "secret", "dbname": "postgres"} | options

    def open_one() -> psycopg.Connection:
        new = psycopg.connect(host="127.0.0.1", port=at or port, autocommit=True, **login)
        new.execute('SET search_path = ag_catalog, "$user", public')
        return new

    wait_until(lambda: open_one().close() is None, 60)
    return open_one()


def sql(query: str, on: psycopg.Connection | None = None) -> list[tuple]:
    done = (on or db).execute(query)
    return done.fetchall() if done.description else []


def value(text: str):
    """An agtype result as a Python value. Vertices and edges carry a type suffix."""
    return json.loads(text.removesuffix("::vertex").removesuffix("::edge"))


def cypher(name: str, query: str, on: psycopg.Connection | None = None) -> list:
    found = sql(f"SELECT * FROM cypher('{name}', $q$ {query} $q$) AS (v agtype)", on)
    return [None if row[0] is None else value(row[0]) for row in found]


def graph(*setup: str) -> str:
    """A new graph after running the setup queries."""
    name = next(names)
    sql(f"SELECT create_graph('{name}')")
    for query in setup:
        cypher(name, query)
    return name


def inside(*command: str, user: str = "postgres") -> str:
    """Runs a command in the main container."""
    run = ["docker", "exec", "-u", user, box, *command]
    done = subprocess.run(run, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr or done.stdout
    return done.stdout


def plan(query: str) -> str:
    return "\n".join(row[0] for row in sql(f"EXPLAIN {query}"))


@probe
def property_graph():
    g = graph("CREATE (:A {x: 1})-[:R {y: 2}]->(:B)")
    assert cypher(g, "MATCH (a:A)-[r:R]->(b:B) RETURN [a.x, r.y, label(b)]") == [[1, 2, "B"]]


@probe
def constraints():
    g = graph("CREATE (:P {id: 1})")
    key = """agtype_access_operator(VARIADIC ARRAY[properties, '"id"'::agtype])"""
    sql(f'CREATE UNIQUE INDEX ON {g}."P" (({key}))')
    sql(f'ALTER TABLE {g}."P" ADD CONSTRAINT has_id CHECK (({key}) IS NOT NULL)')
    refused(lambda: cypher(g, "CREATE (:P {id: 1})"), "duplicate key")
    refused(lambda: cypher(g, "MATCH (p:P) SET p.id = null"), 'check constraint "has_id"')
    # CREATE is refused too, but with an internal error that does not name the constraint.
    refused(lambda: cypher(g, "CREATE (:P {x: 1})"), "invalid perminfoindex")
    assert cypher(g, "MATCH (p:P) RETURN p.id") == [1]


@probe
def nested_values():
    g = graph("CREATE (:A {list: [1, [2, 3]], map: {a: {b: 4}}})")
    query = "MATCH (a:A) RETURN [a.list[1][0], a.map.a.b]"
    assert cypher(g, query) == [[2, 4]]


@probe
def opencypher():
    g = graph("UNWIND range(1, 4) AS i MERGE (:N {id: i})", "MATCH (n:N {id: 4}) DELETE n")
    cypher(g, "MATCH (n:N {id: 1}) SET n.seen = true")
    query = "MATCH (n:N) WITH n ORDER BY n.id DESC RETURN [collect(n.id), sum(n.id), count(n.seen)]"
    assert cypher(g, query) == [[[3, 2, 1], 6, 1]]


@probe
def other_languages():
    g = graph("UNWIND range(1, 3) AS i CREATE (:N {id: i})")
    query = (
        f"SELECT count(*), max(v::int) FROM cypher('{g}', $$ MATCH (n:N) RETURN n.id $$)"
        " AS (v agtype) WHERE v::int > 1"
    )
    assert sql(query) == [(2, 3)]


CHAIN = (
    "UNWIND range(1, 5) AS i CREATE (:N {id: i})",
    "MATCH (a:N), (b:N) WHERE b.id = a.id + 1 CREATE (a)-[:R]->(b)",
)


@probe
def variable_length_paths():
    query = "MATCH (:N {id: 1})-[:R*1..3]->(b) RETURN b.id ORDER BY b.id"
    assert cypher(graph(*CHAIN), query) == [2, 3, 4]


@probe
def shortest_paths():
    # The direct road is longer than the detour, and only the hop count is looked at.
    g = graph(
        "CREATE (a:N {id: 1})-[:R {km: 10}]->(b:N {id: 2}),"
        " (a)-[:R {km: 1}]->(:N {id: 3})-[:R {km: 1}]->(b)"
    )
    ends = [cypher(g, f"MATCH (n:N {{id: {i}}}) RETURN id(n)")[0] for i in (1, 2)]
    call = f"""'"{g}"'::agtype, '{ends[0]}'::agtype, '{ends[1]}'::agtype"""
    for function in ("age_shortest_path", "age_all_shortest_paths"):
        (found,), *others = sql(f"SELECT * FROM {function}({call})")
        assert not others and found.count("::edge") == 1 and '"km": 10' in found, found
    arguments = sql(
        "SELECT pg_get_function_arguments(oid) FROM pg_proc WHERE proname = 'age_shortest_path'"
    )
    assert "weight" not in arguments[0][0]
    query = "MATCH (a:N {id: 1}), (b:N {id: 2}) RETURN shortestPath((a)-[:R*]->(b))"
    refused(lambda: cypher(g, query), "function shortestpath does not exist")


@probe
def user_functions():
    sql(
        "CREATE OR REPLACE FUNCTION public.twice(x agtype) RETURNS agtype LANGUAGE sql"
        " AS $$ SELECT ag_catalog.agtype_mul(x, '2'::ag_catalog.agtype) $$"
    )
    assert cypher(graph(), "RETURN public.twice(21)") == [42]


@probe
def full_text_index():
    g = graph(
        "CREATE (:D {id: 1, t: 'a long text that mentions a graph once among many other words'}),"
        " (:D {id: 2, t: 'graph databases store a graph'}), (:D {id: 3, t: 'cooking'})"
    )
    text = """agtype_access_operator(VARIADIC ARRAY[properties, '"t"'::agtype])"""
    words = f"to_tsvector('english', ag_catalog.agtype_to_text({text}))"
    sql(f'CREATE INDEX {g}_text ON {g}."D" USING gin ({words})')
    query = (
        f"SELECT ag_catalog.agtype_to_text({text.replace('"t"', '"id"')})"
        f""" FROM {g}."D", plainto_tsquery('english', 'graphs') q"""
        f" WHERE {words} @@ q ORDER BY ts_rank({words}, q) DESC"
    )
    with db.transaction():
        sql("SET LOCAL enable_seqscan = off")
        assert f"{g}_text" in plan(query)
        assert [row[0] for row in sql(query)] == ["2", "1"]


@probe
def property_indexes():
    g = graph("UNWIND range(1, 1000) AS i CREATE (:N {id: i})")
    key = """agtype_access_operator(VARIADIC ARRAY[properties, '"id"'::agtype])"""
    sql(f'CREATE INDEX {g}_id ON {g}."N" (({key}))')
    sql(f'ANALYZE {g}."N"')
    query = "MATCH (n:N) WHERE n.id > 990 RETURN count(n)"
    assert f"{g}_id" in plan(f"SELECT * FROM cypher('{g}', $$ {query} $$) AS (v agtype)")
    assert cypher(g, query) == [10]


@probe
def query_plans():
    g = graph("CREATE (:N)")
    query = f"SELECT * FROM cypher('{g}', $$ MATCH (n:N) RETURN n $$) AS (v agtype)"
    assert 'Seq Scan on "N"' in plan(query)
    assert "actual time" in plan(f"(ANALYZE) {query}")


@probe
def acid():
    g = graph("CREATE (:Seed)")
    with db.transaction(force_rollback=True):
        cypher(g, "CREATE (:T {id: 1})")
        cypher(g, "CREATE (:T {id: 2})")
    assert cypher(g, "MATCH (t:T) RETURN count(t)") == [0]
    with db.transaction():
        cypher(g, "CREATE (:T {id: 1})")
        cypher(g, "CREATE (:T {id: 2})")
    with connect() as other:
        assert cypher(g, "MATCH (t:T) RETURN count(t)", other) == [2]


@probe
def isolation_level():
    g = graph("CREATE (:N)")
    with connect() as first, connect() as second:
        for one in (first, second):
            sql("BEGIN ISOLATION LEVEL SERIALIZABLE", one)
            assert cypher(g, "MATCH (n:N) RETURN count(n)", one) == [1]
        for one in (first, second):
            cypher(g, "CREATE (:N)", one)
        sql("COMMIT", first)
        refused(lambda: sql("COMMIT", second), "could not serialize access")


@probe
def concurrent_writers():
    g = graph("CREATE (:N {id: 0})")
    with connect() as first, connect() as second:
        for number, one in enumerate((first, second), 1):
            sql("BEGIN", one)
            sql("SET LOCAL lock_timeout = '2s'", one)
            cypher(g, f"CREATE (:N {{id: {number}}})", one)
        sql("COMMIT", second)
        sql("COMMIT", first)
    assert cypher(g, "MATCH (n:N) RETURN count(n)") == [3]


@probe
def durability_settings():
    for setting in ("on", "off"):
        sql(f"SET synchronous_commit = {setting}")
        assert sql("SHOW synchronous_commit") == [(setting,)]
        cypher(graph(), "CREATE (:N)")
    sql("RESET synchronous_commit")


@probe
def on_disk():
    # A container of its own, without --rm getting in the way of a restart.
    with container(IMAGE, 5432, *PASSWORD, command=SERVER) as (name, first):
        with connect(first) as before:
            sql("SELECT create_graph('kept')", before)
            cypher("kept", "CREATE (:N {id: 7})", before)
            assert sql("SELECT pg_relation_filepath('kept.\"N\"')", before)[0][0]
        subprocess.run(["docker", "restart", name], check=True, capture_output=True)
        listing = ["docker", "port", name, "5432"]
        found = subprocess.run(listing, check=True, capture_output=True, text=True).stdout
        with connect(int(found.split()[0].rsplit(":", 1)[1])) as after:
            assert cypher("kept", "MATCH (n:N) RETURN n.id", after) == [7]


@probe
def server():
    assert sql("SELECT extversion FROM pg_extension WHERE extname = 'age'") == [(VERSION,)]
    assert sql("SELECT inet_server_port()") == [(5432,)]


@probe
def container_image():
    assert sql("SELECT 1") == [(1,)]  # every probe here runs in the published image


@probe
def authentication():
    refused(
        lambda: psycopg.connect(
            host="127.0.0.1", port=port, user="postgres", password="wrong", dbname="postgres"
        ),
        "password authentication failed",
    )


@probe
def role_based_access():
    g, other = graph("CREATE (:N)"), graph("CREATE (:N)")
    sql("CREATE ROLE reader LOGIN PASSWORD 'pw'")
    sql(f"GRANT USAGE ON SCHEMA ag_catalog, {g} TO reader")
    sql(f"GRANT SELECT ON ALL TABLES IN SCHEMA ag_catalog, {g} TO reader")
    with connect(user="reader", password="pw") as reader:
        assert cypher(g, "MATCH (n) RETURN count(n)", reader) == [1]
        refused(lambda: cypher(g, "CREATE (:N)", reader), "permission denied")
        refused(lambda: cypher(other, "MATCH (n) RETURN n", reader), "permission denied")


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
def bulk_import():
    g = graph()
    sql(f"SELECT create_vlabel('{g}', 'City')")
    sql(f"SELECT create_elabel('{g}', 'ROAD')")
    header = "start_id,start_vertex_type,end_id,end_vertex_type,km"
    inside(
        "sh", "-c",
        "mkdir -p /tmp/age && printf 'id,name\\n1,Haifa\\n2,Eilat\\n' > /tmp/age/cities.csv"
        f" && printf '{header}\\n1,City,2,City,360\\n' > /tmp/age/roads.csv",
    )  # fmt: skip
    sql(f"SELECT load_labels_from_file('{g}', 'City', 'cities.csv')")
    sql(f"SELECT load_edges_from_file('{g}', 'ROAD', 'roads.csv')")
    query = "MATCH (a:City)-[r:ROAD]->(b:City) RETURN [a.name, b.name, r.km]"
    assert cypher(g, query) == [["Haifa", "Eilat", "360"]]


@probe
def export():
    g = graph("CREATE (:A {name: 'one'})-[:R {w: 2}]->(:B {name: 'two'})")
    for label, expected in (("A", '{"name": "one"}'), ("R", '{"w": 2}'), ("B", '{"name": "two"}')):
        with db.cursor().copy(f'COPY {g}."{label}" TO STDOUT (FORMAT csv, HEADER)') as copy:
            text = b"".join(copy).decode()
        assert text.splitlines()[0].startswith("id,") and expected.replace('"', '""') in text, text


@probe
def online_backup():
    g = graph("CREATE (:Seed)")
    # pg_basebackup copies the running server while this connection keeps writing.
    copy = "/tmp/backup"
    run = ["docker", "exec", "-u", "postgres", box, "pg_basebackup", "-D", copy, "-c", "fast"]
    backup = subprocess.Popen(run)
    written = 0
    while backup.poll() is None:
        cypher(g, "CREATE (:W)")
        written += 1
    assert backup.returncode == 0 and written > 0
    inside("pg_verifybackup", copy)
    inside("pg_ctl", "-D", copy, "-o", "-p 5434 -k /tmp", "-l", "/tmp/backup.log", "-w", "start")
    try:
        query = f'SELECT count(*) FROM {g}."Seed"'
        assert inside("psql", "-h", "/tmp", "-p", "5434", "-Atc", query).strip() == "1"
    finally:
        inside("pg_ctl", "-D", copy, "-w", "stop")


@probe
def read_replicas():
    g = graph("CREATE (:Seed)")
    copy = "/tmp/standby"
    inside("pg_basebackup", "-D", copy, "-R", "-c", "fast")
    options = "-p 5433 -k /tmp -c shared_preload_libraries=age"
    inside("pg_ctl", "-D", copy, "-o", options, "-l", "/tmp/standby.log", "-w", "start")

    def standby(query: str) -> str:
        setup = 'SET search_path = ag_catalog, "$user", public;'
        where = ("-h", "/tmp", "-p", "5433", "-qAt")
        return inside("psql", *where, "-c", setup, "-c", query).strip()

    try:
        cypher(g, "CREATE (:Later {id: 5})")
        read = f"SELECT * FROM cypher('{g}', $$ MATCH (n:Later) RETURN n.id $$) AS (v agtype)"
        wait_until(lambda: standby(read) == "5")
        refused(
            lambda: standby(f"SELECT * FROM cypher('{g}', $$ CREATE (:Seed) $$) AS (v agtype)"),
            "read-only transaction",
        )
    finally:
        inside("pg_ctl", "-D", copy, "-w", "stop")


@probe
def change_stream():
    g = graph("CREATE (:N {id: 1})")
    sql("SELECT pg_create_logical_replication_slot('changes', 'test_decoding')")
    try:
        cypher(g, "CREATE (:N {id: 2})")
        changes = sql("SELECT data FROM pg_logical_slot_get_changes('changes', NULL, NULL)")
        assert any(f'table {g}."N": INSERT' in row[0] and '"id": 2' in row[0] for row in changes)
    finally:
        sql("SELECT pg_drop_replication_slot('changes')")


@probe
def metrics():
    g = graph()
    query = "SELECT xact_commit, tup_inserted FROM pg_stat_database WHERE datname = 'postgres'"
    before = sql(query)[0]
    cypher(g, "UNWIND range(1, 100) AS i CREATE (:N)")
    sql("SELECT pg_stat_force_next_flush()")
    wait_until(lambda: sql(query)[0][1] >= before[1] + 100)


@probe
def slow_query_log():
    g = graph()
    query = "UNWIND range(1, 200000) AS i WITH i WHERE i % 7 = 0 RETURN count(i) AS slow_one"
    sql("SET log_min_duration_statement = 1")
    try:
        cypher(g, query)
    finally:
        sql("RESET log_min_duration_statement")

    def logged() -> bool:
        logs = subprocess.run(["docker", "logs", box], capture_output=True, text=True).stderr
        return any("duration:" in line and query in line for line in logs.splitlines())

    wait_until(logged)


if __name__ == "__main__":
    with container(IMAGE, 5432, *PASSWORD, command=SERVER) as (box, port):
        with contextlib.closing(connect()) as db:
            sql("CREATE EXTENSION IF NOT EXISTS age")
            main("Apache AGE", VERSION)
