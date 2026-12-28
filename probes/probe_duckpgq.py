# /// script
# requires-python = ">=3.12"
# dependencies = ["duckdb==2.0.1", "numpy==2.5.5"]
# ///
"""Confirms DuckPGQ features by running them. DuckPGQ is a DuckDB community extension,
so this runs DuckDB in this process and installs the extension: uv run probes/probe_duckpgq.py"""

import tempfile
import urllib.request
from pathlib import Path

import duckdb
from common import free_port, main, probe, refused

VERSION = "1.0.0"
# DuckDB reports extensions by commit. This is the commit the community repository
# publishes as 1.0.0 (extensions/duckpgq/description.yml).
COMMIT = "7e300af593"
folder: Path


def database(path: str = ":memory:", **config) -> duckdb.DuckDBPyConnection:
    new = duckdb.connect(path, config=config)
    new.execute("INSTALL duckpgq FROM community")
    new.execute("LOAD duckpgq")
    loaded = "SELECT extension_version FROM duckdb_extensions() WHERE extension_name = 'duckpgq'"
    assert rows(new, loaded) == [(COMMIT,)], rows(new, loaded)
    new.execute("SET active_grammar_extensions = ['duckpgq']")
    return new


def rows(on: duckdb.DuckDBPyConnection, query: str) -> list[tuple]:
    return on.execute(query).fetchall()


def extension(on: duckdb.DuckDBPyConnection, name: str) -> None:
    on.execute(f"INSTALL {name}")
    on.execute(f"LOAD {name}")


def graph(path: str = ":memory:") -> duckdb.DuckDBPyConnection:
    """A chain 1-2-3-4-5 with a shortcut 1-3, and person 9 who knows nobody."""
    new = database(path)
    for query in (
        "CREATE TABLE P(id BIGINT PRIMARY KEY, name VARCHAR, v FLOAT[2])",
        "CREATE TABLE K(src BIGINT REFERENCES P(id), dst BIGINT REFERENCES P(id), km INT)",
        "INSERT INTO P SELECT i, 'p' || i, [i, 0] FROM range(1, 6) t(i)",
        "INSERT INTO P VALUES (9, 'Malmö', [9, 9])",
        "INSERT INTO K VALUES (1, 2, 1), (2, 3, 1), (3, 4, 1), (4, 5, 1), (1, 3, 10)",
        "CREATE PROPERTY GRAPH g VERTEX TABLES (P LABEL person) EDGE TABLES ("
        " K SOURCE KEY (src) REFERENCES P (id) DESTINATION KEY (dst) REFERENCES P (id)"
        " LABEL knows)",
    ):
        new.execute(query)
    return new


def match(pattern: str, columns: str) -> str:
    return f"FROM GRAPH_TABLE (g MATCH {pattern} COLUMNS ({columns})) ORDER BY ALL"


FRIENDS = match("(a:person WHERE a.id = 1)-[k:knows]->(b:person)", "b.name, k.km")


@probe
def property_graph():
    assert rows(graph(), FRIENDS) == [("p2", 1), ("p3", 10)]


@probe
def typed_schema():
    g = graph()
    refused(lambda: g.execute("INSERT INTO K VALUES (1, 2, 'far')"), "Could not convert")


@probe
def constraints():
    g = graph()
    refused(lambda: g.execute("INSERT INTO P (id) VALUES (1)"), "Duplicate key")
    refused(lambda: g.execute("INSERT INTO K VALUES (1, 77, 1)"), "foreign key")
    g.execute("CREATE TABLE C(x INT NOT NULL CHECK (x > 0))")
    refused(lambda: g.execute("INSERT INTO C VALUES (NULL)"), "NOT NULL")
    refused(lambda: g.execute("INSERT INTO C VALUES (-1)"), "CHECK constraint")


@probe
def nested_values():
    g = database()
    g.execute("CREATE TABLE N(l INT[], s STRUCT(a INT, b VARCHAR[]), m MAP(VARCHAR, INT))")
    g.execute("INSERT INTO N VALUES ([1, 2], {'a': 1, 'b': ['x']}, MAP {'k': 3})")
    assert rows(g, "FROM N") == [([1, 2], {"a": 1, "b": ["x"]}, {"k": 3})]


@probe
def temporal_spatial():
    g = database()
    query = "SELECT year(DATE '2026-12-27' + INTERVAL 5 DAY), typeof('POINT(1 2)'::GEOMETRY)"
    assert rows(g, query) == [(2027, "GEOMETRY")]


@probe
def other_languages():
    query = match("(a:person)-[k:knows]->(b:person)", "a.id")
    assert len(rows(graph(), query)) == 5
    # Cypher is not understood.
    refused(lambda: database().execute("MATCH (n) RETURN n"), "syntax error")


@probe
def variable_length_paths():
    query = match("(a:person WHERE a.id = 2)-[k:knows]->{1,2}(b:person)", "b.id")
    assert rows(graph(), query) == [(3,), (4,)]


@probe
def shortest_paths():
    g = graph()
    path = "p = ANY SHORTEST (a:person WHERE a.id = 1)-[k:knows]->+(b:person WHERE b.id = 5)"
    assert rows(g, match(path, "path_length(p)")) == [(3,)]
    # There is no syntax for weights.
    weighted = path.replace("ANY SHORTEST", "ANY CHEAPEST")
    refused(lambda: g.execute(match(weighted, "path_length(p)")), 'at or near "CHEAPEST"')
    weighted = path.replace("k:knows", "k:knows COST k.km")
    refused(lambda: g.execute(match(weighted, "path_length(p)")), 'at or near "COST"')


@probe
def user_functions():
    g = graph()
    g.execute("CREATE MACRO double_it(x) AS x * 2")
    g.create_function("add_one", lambda x: x + 1, ["BIGINT"], "BIGINT", side_effects=False)
    friend = "(a:person WHERE a.id = 4)-[k:knows]->(b:person)"
    assert rows(g, match(friend, "double_it(add_one(b.id))")) == [(12,)]


@probe
def graph_algorithms():
    g = graph()
    ranks = dict(rows(g, "FROM pagerank(g, person, knows)"))
    assert max(ranks, key=ranks.get) == 5, ranks
    groups = dict(rows(g, "FROM weakly_connected_component(g, person, knows)"))
    assert groups[1] == groups[5] != groups[9], groups
    clustering = dict(rows(g, "FROM local_clustering_coefficient(g, person, knows)"))
    assert clustering[1] == 1 and clustering[5] == 0, clustering


NEAREST = "SELECT id FROM P ORDER BY array_distance(v, [2, 0.1]::FLOAT[2]) LIMIT 1"


@probe
def vector_index():
    g = graph()
    extension(g, "vss")
    g.execute("CREATE INDEX near ON P USING HNSW (v)")
    assert "Hnsw Index Scan" in rows(g, f"EXPLAIN {NEAREST}")[0][1]
    assert rows(g, NEAREST) == [(2,)]
    # Saving the index to disk is experimental and off.
    disk = graph(str(folder / "vss.db"))
    extension(disk, "vss")
    create = "CREATE INDEX near ON P USING HNSW (v)"
    refused(lambda: disk.execute(create), "hnsw_enable_experimental_persistence")


@probe
def graph_vector_queries():
    pattern = "(a:person)-[k:knows]->(b:person)"
    query = (
        f"WITH near AS MATERIALIZED ({NEAREST}) SELECT t.name FROM GRAPH_TABLE"
        f" (g MATCH {pattern} COLUMNS (a.id AS source, b.name)) t"
        " JOIN near ON t.source = near.id"
    )
    assert rows(graph(), query) == [("p3",)]


@probe
def full_text_index():
    g = database()
    extension(g, "fts")
    g.execute("CREATE TABLE D(id INT, t VARCHAR)")
    g.execute(
        "INSERT INTO D VALUES (1, 'one graph among many other words'),"
        " (2, 'graph databases store a graph'), (3, 'cooking')"
    )
    g.execute("PRAGMA create_fts_index('D', 'id', 't')")
    query = (
        "SELECT id FROM (SELECT id, fts_main_D.match_bm25(id, 'graphs') AS score FROM D)"
        " WHERE score IS NOT NULL ORDER BY score DESC"
    )
    assert rows(g, query) == [(2,), (1,)]


@probe
def on_disk():
    # 384 MB of text in a database read back with 64 MB of memory.
    path = str(folder / "big.db")
    writer = duckdb.connect(path)
    writer.execute(
        "CREATE TABLE B AS SELECT md5(i::VARCHAR) || md5((i + 1)::VARCHAR)"
        " || md5((i + 2)::VARCHAR) || md5((i + 3)::VARCHAR) AS s FROM range(3000000) t(i)"
    )
    writer.close()
    assert Path(path).stat().st_size > 2 * 64 * 10**6
    reader = database(path, memory_limit="64MB")
    assert rows(reader, "SELECT count(*), sum(length(s)) FROM B") == [(3000000, 384000000)]
    # The graph itself survives the restart too.
    graph(str(folder / "kept.db")).close()
    assert rows(database(str(folder / "kept.db")), FRIENDS) == [("p2", 1), ("p3", 10)]


@probe
def in_memory():
    before = set(Path.cwd().iterdir())
    g = graph()
    assert rows(g, "SELECT path FROM duckdb_databases() WHERE database_name = 'memory'") == [
        (None,)
    ]
    assert rows(g, FRIENDS) == [("p2", 1), ("p3", 10)]
    assert set(Path.cwd().iterdir()) == before


@probe
def property_indexes():
    g = database()
    g.execute("CREATE TABLE T AS SELECT i FROM range(1000000) t(i)")
    g.execute("CREATE INDEX ids ON T(i)")

    def plan(condition: str) -> str:
        return rows(g, f"EXPLAIN ANALYZE SELECT * FROM T WHERE {condition}")[0][1]

    assert "Index Scan" in plan("i = 500")
    # A range does not use the index.
    assert "Sequential Scan" in plan("i BETWEEN 500 AND 503")


@probe
def acid():
    path = str(folder / "acid.db")
    connection = database(path)
    connection.execute("CREATE TABLE T(i INT)")
    for query in ("BEGIN", "INSERT INTO T VALUES (1)", "INSERT INTO T VALUES (2)", "ROLLBACK"):
        connection.execute(query)
    assert rows(connection, "SELECT count(*) FROM T") == [(0,)]
    for query in ("BEGIN", "INSERT INTO T VALUES (1)", "INSERT INTO T VALUES (2)", "COMMIT"):
        connection.execute(query)
    connection.close()
    assert rows(database(path), "SELECT count(*) FROM T") == [(2,)]


def two_writers() -> tuple[duckdb.DuckDBPyConnection, duckdb.DuckDBPyConnection]:
    """Two transactions that have each read both rows."""
    first = database()
    first.execute("CREATE TABLE T(i INT, v INT)")
    first.execute("INSERT INTO T VALUES (1, 0), (2, 0)")
    second = first.cursor()
    for connection in (first, second):
        connection.execute("BEGIN")
        assert rows(connection, "SELECT sum(v) FROM T") == [(0,)]
    return first, second


@probe
def isolation_level():
    first, second = two_writers()
    first.execute("UPDATE T SET v = 1 WHERE i = 1")
    second.execute("UPDATE T SET v = 1 WHERE i = 2")
    first.execute("COMMIT")
    # The second still sees its snapshot, and write skew is allowed: not serializable.
    assert rows(second, "SELECT sum(v) FROM T") == [(1,)]
    second.execute("COMMIT")
    assert rows(first, "SELECT sum(v) FROM T") == [(2,)]


@probe
def concurrent_writers():
    first, second = two_writers()
    first.execute("UPDATE T SET v = 1 WHERE i = 1")
    second.execute("UPDATE T SET v = 2 WHERE i = 2")
    first.execute("COMMIT")
    second.execute("COMMIT")
    assert rows(first, "SELECT sum(v) FROM T") == [(3,)]


@probe
def embedded():
    # The engine and the extension are libraries inside this Python process.
    assert duckdb.__version__ == "2.0.1"
    assert rows(graph(), FRIENDS) == [("p2", 1), ("p3", 10)]


def serving(on: duckdb.DuckDBPyConnection) -> str:
    """Starts a Quack server on this database and gives its address."""
    extension(on, "quack")
    address = f"quack:127.0.0.1:{free_port()}"
    on.execute(f"CALL quack_serve('{address}', token='secret-token')").fetchall()
    return address


def client() -> duckdb.DuckDBPyConnection:
    new = database()
    extension(new, "quack")
    return new


@probe
def server():
    g = graph()
    address = serving(g)
    try:
        other = client()
        other.execute(f"ATTACH '{address}' AS remote (TOKEN 'secret-token')")
        assert rows(other, "SELECT name FROM remote.P WHERE id = 9") == [("Malmö",)]
        # A graph query cannot be sent to the server: its sessions lack the graph grammar.
        send = f"FROM quack_query('{address}', '{FRIENDS.replace('1', '2')}', token='secret-token')"
        refused(lambda: other.execute(send), 'at or near "MATCH"')
    finally:
        g.execute(f"CALL quack_stop('{address}')")


@probe
def authentication():
    g = database()
    address = serving(g)
    try:
        other = client()
        ask = f"FROM quack_query('{address}', 'SELECT 42', token='{{}}')"
        assert rows(other, ask.format("secret-token")) == [(42,)]
        refused(lambda: other.execute(ask.format("wrong")), "Authentication failed")
    finally:
        g.execute(f"CALL quack_stop('{address}')")


@probe
def http_api():
    g = database()
    address = serving(g)
    try:
        url = f"http://{address.removeprefix('quack:')}"
        greeting = urllib.request.urlopen(url, timeout=10).read()
        assert b"DuckDB Quack RPC endpoint" in greeting, greeting
        # It speaks HTTP, but a query as text from another client is not understood.
        request = urllib.request.Request(f"{url}/quack", b"SELECT 42")
        reply = urllib.request.urlopen(request, timeout=10)
        assert reply.headers["Content-Type"] == "application/vnd.duckdb"
        assert b"Failed to deserialize" in reply.read()
    finally:
        g.execute(f"CALL quack_stop('{address}')")


@probe
def encryption_at_rest():
    path = folder / "secret.db"
    g = database()
    g.execute(f"ATTACH '{path}' AS s (ENCRYPTION_KEY 'right-key')")
    g.execute("CREATE TABLE s.t AS SELECT 'PLAINTEXTMARKER' AS v")
    g.execute("DETACH s")
    assert b"PLAINTEXTMARKER" not in path.read_bytes()
    refused(lambda: g.execute(f"ATTACH '{path}' AS s"), "without a key")
    wrong = f"ATTACH '{path}' AS s (ENCRYPTION_KEY 'other')"
    refused(lambda: g.execute(wrong), "Wrong encryption key")


@probe
def bulk_import():
    (folder / "p.csv").write_text("id,name\n1,Ada\n2,Bo\n")
    database().execute(f"COPY (SELECT 1 AS src, 2 AS dst) TO '{folder / 'k.parquet'}'")
    g = database()
    g.execute("CREATE TABLE P(id BIGINT PRIMARY KEY, name VARCHAR)")
    g.execute("CREATE TABLE K(src BIGINT, dst BIGINT)")
    g.execute(f"COPY P FROM '{folder / 'p.csv'}' (HEADER)")
    g.execute(f"COPY K FROM '{folder / 'k.parquet'}'")
    g.execute(
        "CREATE PROPERTY GRAPH g VERTEX TABLES (P) EDGE TABLES (K SOURCE KEY (src)"
        " REFERENCES P (id) DESTINATION KEY (dst) REFERENCES P (id) LABEL knows)"
    )
    assert rows(g, match("(a:P)-[k:knows]->(b:P)", "a.name, b.name")) == [("Ada", "Bo")]


@probe
def export():
    target = folder / "exported"
    graph().execute(f"EXPORT DATABASE '{target}'")
    assert "Malmö" in (target / "p.csv").read_text()
    copy = database()
    copy.execute(f"IMPORT DATABASE '{target}'")
    # The property graph definition came along.
    assert rows(copy, FRIENDS) == [("p2", 1), ("p3", 10)]


@probe
def query_plans():
    g = graph()
    plan = rows(g, f"EXPLAIN {FRIENDS}")[0][1]
    assert "Join" in plan and "Scan" in plan, plan
    assert "Total Time" in rows(g, f"EXPLAIN ANALYZE {FRIENDS}")[0][1]


@probe
def change_stream():
    g = graph()
    g.execute("CREATE TABLE log(id BIGINT)")
    g.execute(
        "CREATE TRIGGER added AFTER INSERT ON P REFERENCING NEW TABLE AS new"
        " FOR EACH STATEMENT INSERT INTO log SELECT id FROM new"
    )
    g.execute("INSERT INTO P (id) VALUES (10)")
    assert rows(g, "FROM log") == [(10,)]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary)
        main("DuckPGQ", VERSION)
