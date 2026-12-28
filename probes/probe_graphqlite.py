# /// script
# requires-python = ">=3.12"
# dependencies = ["graphqlite==1.0.0", "sqlite-vec==0.1.9"]
# ///
"""Confirms GraphQLite features by running them. GraphQLite is a SQLite extension, so
this loads it into this process and downloads the Linux shell, which needs glibc 2.38
(Ubuntu 24.04 has it): uv run probes/probe_graphqlite.py"""

import importlib.metadata
import platform
import secrets
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import graphqlite
import sqlite_vec
from common import download, main, probe, refused

VERSION = "1.0.0"
SHELLS = {
    "x86_64": "84475138269962035d8332047c6d80ab3ca68ebdf3cd14fe6cf9ea1d24dfba07",
    "aarch64": "b6e6a7e812c1406ab8793441479013d43068f075d92fa9cd25be391be1f0cc47",
}
folder: Path


def graph(*setup: str, path: object = ":memory:") -> graphqlite.Connection:
    """A database, in memory unless a path is given, after running the setup queries."""
    new = graphqlite.connect(path)
    # No transaction is opened unless a probe asks for one.
    new.sqlite_connection.isolation_level = None
    for query in setup:
        new.cypher(query)
    return new


def rows(on: graphqlite.Connection, query: str) -> list[list]:
    return [list(row.values()) for row in on.cypher(query).to_list()]


def sql(on: graphqlite.Connection, query: str) -> list[tuple]:
    return on.sqlite_connection.execute(query).fetchall()


CHAIN = (
    "UNWIND range(1, 5) AS i CREATE (:N {id: i})",
    "MATCH (a:N), (b:N) WHERE b.id = a.id + 1 CREATE (a)-[:R]->(b)",
)
ROADS = (
    "CREATE (a:N {id: '1'})-[:R {km: 10}]->(b:N {id: '2'}),"
    " (a)-[:R {km: 1}]->(:N {id: '3'})-[:R {km: 1}]->(b)"
)


@probe
def property_graph():
    g = graph("CREATE (:A {x: 1})-[:R {y: 2}]->(:B)")
    assert rows(g, "MATCH (a:A)-[r:R]->(b) RETURN a.x, type(r), r.y, labels(b)") == [
        [1, "R", 2, ["B"]]
    ]


@probe
def typed_schema():
    g = graph("CREATE (:A {x: 1})", "CREATE (:A {x: 'one'})")
    found = [value for [value] in rows(g, "MATCH (a:A) RETURN a.x")]
    assert sorted(found, key=str) == [1, "one"], found
    # And no type can be declared.
    typed = "CREATE CONSTRAINT t FOR (a:A) REQUIRE a.x IS :: INTEGER"
    refused(lambda: g.cypher(typed), "invalid CREATE CONSTRAINT")


@probe
def constraints():
    g = graph(
        "CREATE CONSTRAINT one FOR (p:P) REQUIRE p.id IS UNIQUE",
        "CREATE CONSTRAINT two FOR (p:P) REQUIRE p.id IS NOT NULL",
        "CREATE (:P {id: 1})",
    )
    refused(lambda: g.cypher("CREATE (:P {id: 1})"), "same value")
    refused(lambda: g.cypher("CREATE (:P {x: 1})"), "must have the property")
    links = "CREATE CONSTRAINT three FOR ()-[r:R]-() REQUIRE r.id IS UNIQUE"
    refused(lambda: g.cypher(links), "relationship constraints are not supported")


@probe
def nested_values():
    g = graph("CREATE (:A {list: [1, [2, 3]], map: {x: {y: 2}}})")
    assert rows(g, "MATCH (a:A) RETURN a.list, a.map.x.y") == [[[1, [2, 3]], 2]]


@probe
def temporal_spatial():
    g = graph("CREATE (:A {d: date('2026-12-27'), p: point({latitude: 32, longitude: 34})})")
    query = "MATCH (a:A) RETURN date(a.d).year, distance(a.p, point({latitude: 33, longitude: 34}))"
    year, meters = rows(g, query)[0]
    assert year == 2026 and 110_000 < meters < 112_500


@probe
def variable_length_paths():
    query = "MATCH (:N {id: 1})-[:R*1..3]->(b) RETURN b.id ORDER BY b.id"
    assert rows(graph(*CHAIN), query) == [[2], [3], [4]]


@probe
def shortest_paths():
    query = "MATCH p = shortestPath((:N {id: 1})-[:R*]->(:N {id: 5})) RETURN length(p)"
    assert rows(graph(*CHAIN), query) == [[4]]
    # By weight, the detour is shorter than the direct road.
    roads = graph(ROADS)
    [[found]] = rows(roads, "RETURN dijkstra('1', '2', 'km')")
    assert found["path"] == ["1", "3", "2"] and found["distance"] == 2, found


@probe
def user_functions():
    g = graph()
    g.sqlite_connection.create_function("double_it", 1, lambda x: x * 2)
    assert sql(g, "SELECT double_it(21)") == [(42,)]
    # Cypher cannot call it.
    refused(lambda: g.cypher("RETURN double_it(21)"), "UnknownFunction")
    refused(lambda: g.cypher("CALL double_it(21)"), "ProcedureNotFound")


@probe
def graph_algorithms():
    g = graph(ROADS, "CREATE (:N {id: '9'})")
    [[ranks]] = rows(g, "RETURN pageRank()")
    assert max(ranks, key=lambda row: row["score"])["user_id"] == "2", ranks
    for call, column in (("weaklyConnectedComponents", "component"), ("louvain", "community")):
        [[found]] = rows(g, f"RETURN {call}()")
        groups = {row["user_id"]: row[column] for row in found}
        assert groups["1"] == groups["2"] != groups["9"], groups


def embeddings() -> graphqlite.Connection:
    """Three documents in the graph, with their vectors in a sqlite-vec table."""
    g = graph(
        "CREATE (:D {id: '1'}), (:D {id: '2'}), (:D {id: '3'})",
    )
    sqlite_vec.load(g.sqlite_connection)
    sql(g, "CREATE VIRTUAL TABLE near USING vec0(doc TEXT PRIMARY KEY, v FLOAT[2])")
    sql(g, "INSERT INTO near VALUES ('1', '[1, 0]'), ('2', '[0, 9]'), ('3', '[5, 5]')")
    return g


@probe
def vector_index():
    g = embeddings()
    query = "SELECT doc FROM near WHERE v MATCH '[1, 0.1]' AND k = 2 ORDER BY distance"
    assert sql(g, query) == [("1",), ("3",)]
    # sqlite-vec compares every vector, and GraphQLite has no vector index of its own.
    index = "CREATE VECTOR INDEX near FOR (d:D) ON (d.v)"
    refused(lambda: g.cypher(index), "syntax error, unexpected IDENTIFIER")


@probe
def full_text_index():
    g = graph(
        "CREATE (:D {id: 1, t: 'one graph among many other words'}),"
        " (:D {id: 2, t: 'graph databases store a graph'}), (:D {id: 3, t: 'cooking'})"
    )
    sql(g, "CREATE VIRTUAL TABLE words USING fts5(node UNINDEXED, t)")
    sql(
        g,
        "INSERT INTO words SELECT p.node_id, p.value FROM node_props_text p"
        " JOIN property_keys k ON k.id = p.key_id WHERE k.key = 't'",
    )
    assert sql(g, "SELECT node FROM words WHERE words MATCH 'graph' ORDER BY rank") == [(2,), (1,)]
    search = "CALL db.index.fulltext.queryNodes('words', 'graph')"
    refused(lambda: g.cypher(search), "ProcedureNotFound")


# 100,000 nodes of 2 KB of text, then a fresh process that reads one of them.
READ = """
import graphqlite, sys
g = graphqlite.connect(sys.argv[1])
found = g.cypher("MATCH (n:B {id: 'n99999'}) RETURN size(n.t) AS s").to_list()
peak = [line for line in open("/proc/self/status") if line.startswith("VmHWM")][0]
print(found[0]["s"], int(peak.split()[1]) * 1024)
"""


@probe
def on_disk():
    path = folder / "big.db"
    g = graphqlite.Graph(str(path))
    for start in range(0, 100_000, 10_000):
        batch = range(start, start + 10_000)
        g.insert_nodes_bulk([(f"n{i}", {"t": secrets.token_hex(1024)}, "B") for i in batch])
    g.close()
    done = subprocess.run(
        [sys.executable, "-c", READ, str(path)], capture_output=True, text=True, check=True
    )
    size, peak = map(int, done.stdout.split())
    # The process that answered never held as much memory as the database takes on disk.
    assert size == 2048 and peak < path.stat().st_size / 2, (peak, path.stat().st_size)


@probe
def in_memory():
    before = set(Path.cwd().iterdir())
    g = graph("CREATE (:N)")
    assert rows(g, "MATCH (n) RETURN count(n)") == [[1]]
    assert sql(g, "PRAGMA database_list") == [(0, "main", "")]
    assert set(Path.cwd().iterdir()) == before


@probe
def property_indexes():
    g = graph("UNWIND range(1, 1000) AS i CREATE (:N {age: i})")
    query = "MATCH (n:N) WHERE n.age > 997 RETURN n.age"
    [profile] = g.cypher(f"PROFILE {query}").to_list()
    used = [line for line in profile["plan"] if "idx_node_props_int_key_value" in line]
    assert any("value>?" in line for line in used) and profile["rows"] == 3, profile["plan"]


@probe
def acid():
    path = folder / "acid.db"
    g = graph(path=path)
    for end, expected in (("ROLLBACK", 0), ("COMMIT", 2)):
        sql(g, "BEGIN")
        g.cypher("CREATE (:T)")
        g.cypher("CREATE (:T)")
        sql(g, end)
        assert rows(g, "MATCH (t:T) RETURN count(t)") == [[expected]]
    g.close()
    assert rows(graph(path=path), "MATCH (t:T) RETURN count(t)") == [[2]]


@probe
def isolation_level():
    path = folder / "isolation.db"
    writer = graph("CREATE (:T)", path=path)
    reader = graph(path=path)
    count = "MATCH (t:T) RETURN count(t)"
    sql(writer, "BEGIN")
    writer.cypher("CREATE (:T)")
    assert rows(reader, count) == [[1]]
    sql(writer, "COMMIT")
    assert rows(reader, count) == [[2]]


@probe
def concurrent_writers():
    path = folder / "writers.db"
    first = graph(path=path)
    second = graphqlite.connect(path, timeout=0.2)
    sql(first, "BEGIN")
    first.cypher("CREATE (:W)")
    refused(lambda: second.cypher("CREATE (:W)"), "locked by another connection")
    sql(first, "COMMIT")
    second.cypher("CREATE (:W)")


@probe
def durability_settings():
    g = graph(path=folder / "durability.db")
    for mode, number in (("OFF", 0), ("NORMAL", 1), ("FULL", 2)):
        sql(g, f"PRAGMA synchronous = {mode}")
        assert sql(g, "PRAGMA synchronous") == [(number,)]
        g.cypher("CREATE (:N)")
    assert sql(g, "PRAGMA journal_mode = WAL") == [("wal",)]


@probe
def embedded():
    # The engine is a library inside this Python process.
    assert importlib.metadata.version("graphqlite") == VERSION
    g = graph()
    assert g.capabilities().graphqlite_version == VERSION
    assert rows(g, "RETURN 40 + 2") == [[42]]


@probe
def online_backup():
    path = folder / "live.db"
    g = graph("UNWIND range(1, 200) AS i CREATE (:W {i: i})", path=path)
    other = graph(path=path)
    written = []

    def write(status: int, remaining: int, total: int) -> None:
        if len(written) < 3:
            other.cypher("CREATE (:W)")
            written.append(remaining)

    copy = sqlite3.connect(folder / "copy.db")
    g.sqlite_connection.backup(copy, pages=1, progress=write)
    copy.close()
    assert len(written) == 3
    assert rows(graph(path=folder / "copy.db"), "MATCH (w:W) RETURN count(w)") == [[203]]


@probe
def bulk_import():
    g = graphqlite.Graph(":memory:")
    done = g.insert_graph_bulk([("a", {}, "P"), ("b", {}, "P")], [("a", "b", {}, "KNOWS")])
    assert (done.nodes_inserted, done.edges_inserted) == (2, 1)
    query = "MATCH (a:P)-[:KNOWS]->(b:P) RETURN a.id, b.id"
    assert rows(g.connection, query) == [["a", "b"]]
    (folder / "people.csv").write_text("name\nAda\nBo\n")
    loaded = graph(
        f"LOAD CSV WITH HEADERS FROM 'file://{folder / 'people.csv'}' AS row"
        " CREATE (:P {name: row.name})"
    )
    assert rows(loaded, "MATCH (p:P) RETURN p.name ORDER BY p.name") == [["Ada"], ["Bo"]]


@probe
def export():
    source = graph("CREATE (:City {name: 'Malmö'})-[:IN {since: 1275}]->(:Country)")
    script = "\n".join(source.sqlite_connection.iterdump())
    assert "Malmö" in script and "CREATE TABLE" in script
    with sqlite3.connect(folder / "restored.db") as restored:
        restored.executescript(script)
    query = "MATCH (c:City)-[r:IN]->(:Country) RETURN c.name, r.since"
    assert rows(graph(path=folder / "restored.db"), query) == [["Malmö", 1275]]


@probe
def query_plans():
    g = graph("CREATE (:N)")
    [[explained]] = rows(g, "EXPLAIN MATCH (n:N) RETURN n")
    assert "SQL: SELECT" in explained, explained
    [profile] = g.cypher("PROFILE MATCH (n:N) RETURN n").to_list()
    assert profile["rows"] == 1 and any("SEARCH" in line for line in profile["plan"]), profile


@probe
def command_line():
    machine = platform.machine()
    release = f"https://github.com/colliery-io/graphqlite/releases/download/v{VERSION}"
    shell = download(f"{release}/gqlite-linux-{machine}", SHELLS[machine])
    done = subprocess.run(
        [shell, str(folder / "shell.db")],
        input="CREATE (:A {x: 40 + 2});\nMATCH (a:A) RETURN a.x;\n",
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "42" in done.stdout.split(), done.stdout + done.stderr


@probe
def change_stream():
    g = graph()
    sql(g, "CREATE TABLE log(node INT)")
    sql(g, "CREATE TRIGGER added AFTER INSERT ON nodes BEGIN INSERT INTO log VALUES (new.id); END")
    g.cypher("CREATE (:A)")
    assert sql(g, "SELECT count(*) FROM log") == [(1,)]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary)
        main("GraphQLite", VERSION)
