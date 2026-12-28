# /// script
# requires-python = ">=3.12"
# dependencies = ["kuzu==0.11.3"]
# ///
"""Confirms Kuzu features by running them. Kuzu is a library, so this runs it in
this process and downloads the Linux command-line shell: uv run probes/probe_kuzu.py"""

import importlib.metadata
import platform
import secrets
import subprocess
import tarfile
import tempfile
from pathlib import Path

import kuzu
from common import download, main, probe, refused

VERSION = "0.11.3"
SHELLS = {
    "x86_64": "5b6c589b34f1b661b1d58fd35003cb2212cdfd53b8dd660e343adb25754c5003",
    "aarch64": "2805b5b0e8a9cb869394d24af31e8f6a19925af123b768d33446d53c6ec42613",
}
folder: Path


def database(path: str = ":memory:", memory: int = 256) -> kuzu.Connection:
    return kuzu.Connection(kuzu.Database(path, buffer_pool_size=memory * 2**20))


def graph(*setup: str) -> kuzu.Connection:
    """A new in-memory database after running the setup queries."""
    new = database()
    for query in setup:
        new.execute(query)
    return new


def rows(on: kuzu.Connection, query: str) -> list[list]:
    return on.execute(query).get_all()


SCHEMA = (
    "CREATE NODE TABLE N(id INT64 PRIMARY KEY, name STRING)",
    "CREATE REL TABLE R(FROM N TO N, km INT64)",
)
CHAIN = (
    *SCHEMA,
    "UNWIND range(1, 5) AS i CREATE (:N {id: i})",
    "MATCH (a:N), (b:N) WHERE b.id = a.id + 1 CREATE (a)-[:R {km: 1}]->(b)",
)


@probe
def property_graph():
    g = graph(*SCHEMA, "CREATE (:N {id: 1, name: 'a'})-[:R {km: 2}]->(:N {id: 2})")
    query = "MATCH (a:N)-[r:R]->(:N) RETURN label(a), label(r), a.name, r.km"
    assert rows(g, query) == [["N", "R", "a", 2]]


@probe
def typed_schema():
    g = graph(*SCHEMA)
    refused(lambda: g.execute("CREATE (:N {id: 'one'})"), "expected INT64")
    refused(lambda: g.execute("CREATE (:N {id: 1, age: 5})"), "Cannot find property age")
    refused(lambda: g.execute("CREATE (:Other {id: 1})"), "Table Other does not exist")


@probe
def constraints():
    g = graph(*SCHEMA, "CREATE (:N {id: 1})")
    refused(lambda: g.execute("CREATE (:N {id: 1})"), "uniqueness constraint")
    refused(lambda: g.execute("CREATE (:N {id: NULL})"), "non-null constraint")
    g.execute("CREATE REL TABLE S(FROM N TO N, ONE_ONE)")
    g.execute("CREATE (:N {id: 2}), (:N {id: 3})")
    link = "MATCH (a:N {{id: 1}}), (b:N {{id: {}}}) CREATE (a)-[:S]->(b)"
    g.execute(link.format(2))
    refused(lambda: g.execute(link.format(3)), "multiplicity constraint")
    # No constraint can be declared on any other property.
    other = "CREATE CONSTRAINT one FOR (n:N) REQUIRE n.name IS UNIQUE"
    refused(lambda: g.execute(other), "Invalid input <CREATE CONSTRAINT")


@probe
def nested_values():
    g = graph(
        "CREATE NODE TABLE A(id INT64 PRIMARY KEY, l INT64[], s STRUCT(a INT64, b STRING[]),"
        " m MAP(STRING, INT64))",
        "CREATE (:A {id: 1, l: [1, 2], s: {a: 1, b: ['x']}, m: map(['k'], [3])})",
    )
    query = "MATCH (a:A) RETURN a.l, a.s, a.m"
    assert rows(g, query) == [[[1, 2], {"a": 1, "b": ["x"]}, {"k": 3}]]


@probe
def temporal_spatial():
    query = "RETURN date_part('year', date('2026-12-27') + interval('5 days'))"
    assert rows(graph(), query) == [[2027]]
    g = graph()
    refused(lambda: g.execute("RETURN point({x: 1, y: 2})"), "function POINT does not exist")
    for kind in ("POINT", "GEOMETRY"):
        table = f"CREATE NODE TABLE S(id INT64 PRIMARY KEY, at {kind})"
        refused(lambda table=table: g.execute(table), f"{kind} is neither an internal type")


@probe
def opencypher():
    g = graph(*SCHEMA, "UNWIND range(1, 4) AS i MERGE (:N {id: i})")
    g.execute("MATCH (n:N {id: 4}) DELETE n")
    g.execute("MATCH (n:N) SET n.name = 'n' + CAST(n.id AS STRING)")
    query = "MATCH (n:N) WITH n ORDER BY n.id DESC LIMIT 10 RETURN collect(n.name), sum(n.id)"
    assert rows(g, query) == [[["n3", "n2", "n1"], 6]]


@probe
def variable_length_paths():
    query = "MATCH (:N {id: 1})-[:R*1..3]->(b:N) RETURN b.id ORDER BY b.id"
    assert rows(graph(*CHAIN), query) == [[2], [3], [4]]


@probe
def shortest_paths():
    query = "MATCH (:N {id: 1})-[r:R* SHORTEST 1..10]->(:N {id: 5}) RETURN length(r)"
    assert rows(graph(*CHAIN), query) == [[4]]
    # The direct road is longer than the detour.
    roads = graph(
        *SCHEMA,
        "CREATE (a:N {id: 1})-[:R {km: 10}]->(b:N {id: 2}),"
        " (a)-[:R {km: 1}]->(:N {id: 3})-[:R {km: 1}]->(b)",
    )
    query = "MATCH (:N {id: 1})-[r:R* WSHORTEST(km)]->(:N {id: 2}) RETURN cost(r), size(nodes(r))"
    assert rows(roads, query) == [[2.0, 1]]


@probe
def user_functions():
    g = graph("CREATE MACRO double_it(x) AS x * 2")
    g.create_function("add_one", lambda x: x + 1, ["INT64"], "INT64")
    assert rows(g, "RETURN add_one(double_it(20))") == [[41]]


@probe
def graph_algorithms():
    g = graph(*CHAIN, "CREATE (:N {id: 9})", "CALL project_graph('g', ['N'], ['R'])")
    ranks = rows(g, "CALL page_rank('g') RETURN node.id, rank ORDER BY rank DESC")
    assert ranks[0][0] == 5, ranks
    for algorithm, column in [("weakly_connected_components", "group_id"), ("louvain", None)]:
        column = column or "louvain_id"
        query = f"CALL {algorithm}('g') RETURN node.id, {column} ORDER BY node.id"
        groups = dict(rows(g, query))
        assert groups[1] == groups[2] != groups[9], groups
    query = "CALL strongly_connected_components('g') RETURN count(DISTINCT group_id)"
    assert rows(g, query) == [[6]]


def documents() -> kuzu.Connection:
    return graph(
        "CREATE NODE TABLE D(id INT64 PRIMARY KEY, v FLOAT[2], t STRING)",
        "CREATE REL TABLE ABOUT(FROM D TO D)",
        "CREATE (:D {id: 1, v: [1.0, 0.0], t: 'one graph among many other words'}),"
        " (:D {id: 2, v: [0.0, 9.0], t: 'graph databases store a graph'}),"
        " (:D {id: 3, v: [5.0, 5.0], t: 'cooking'})",
        "MATCH (a:D {id: 1}), (b:D {id: 3}) CREATE (a)-[:ABOUT]->(b)",
        "CALL CREATE_VECTOR_INDEX('D', 'near', 'v', metric := 'l2')",
    )


@probe
def vector_index():
    g = documents()
    query = "CALL QUERY_VECTOR_INDEX('D', 'near', [1.0, 0.1], 2) RETURN node.id ORDER BY distance"
    assert rows(g, query) == [[1], [3]]
    listed = rows(g, "CALL show_indexes() RETURN index_name, index_type")
    assert ["near", "HNSW"] in listed, listed


@probe
def graph_vector_queries():
    query = (
        "CALL QUERY_VECTOR_INDEX('D', 'near', [1.0, 0.1], 1) WITH node"
        " MATCH (node)-[:ABOUT]->(x:D) RETURN x.t"
    )
    assert rows(documents(), query) == [["cooking"]]


@probe
def full_text_index():
    g = documents()
    g.execute("CALL CREATE_FTS_INDEX('D', 'words', ['t'])")
    query = "CALL QUERY_FTS_INDEX('D', 'words', 'graphs') RETURN node.id ORDER BY score DESC"
    # "graphs" finds "graph" through stemming, and the text with two of them ranks first.
    assert rows(g, query) == [[2], [1]]


@probe
def property_indexes():
    g = graph(*SCHEMA)
    for index in ("CREATE INDEX i FOR (n:N) ON (n.name)", "CREATE INDEX i ON N(name)"):
        refused(lambda index=index: g.execute(index), "Invalid input <CREATE INDEX")


@probe
def on_disk():
    # 160,000 nodes of 2 KB of random text: more than twice the buffer pool given to the reader.
    path, texts = folder / "big", folder / "big.csv"
    with texts.open("w") as file:
        file.writelines(f"{i},{secrets.token_hex(1024)}\n" for i in range(160_000))
    writer = database(str(path), memory=1024)
    writer.execute("CREATE NODE TABLE B(id INT64 PRIMARY KEY, t STRING)")
    writer.execute(f"COPY B FROM '{texts}'")
    writer.close()
    writer.database.close()
    assert path.stat().st_size > 2 * 128 * 2**20, path.stat().st_size
    reader = database(str(path), memory=128)
    query = "MATCH (b:B) RETURN count(*), sum(size(b.t))"
    assert rows(reader, query) == [[160_000, 160_000 * 2048]]


@probe
def in_memory():
    before = set(Path.cwd().iterdir())
    g = graph(*SCHEMA, "CREATE (:N {id: 1})")
    assert rows(g, "MATCH (n:N) RETURN count(*)") == [[1]]
    assert set(Path.cwd().iterdir()) == before and not Path(":memory:").exists()


@probe
def acid():
    path = str(folder / "acid")
    connection = database(path)
    for query in (*SCHEMA, "BEGIN TRANSACTION", "CREATE (:N {id: 1})", "CREATE (:N {id: 2})"):
        connection.execute(query)
    connection.execute("ROLLBACK")
    assert rows(connection, "MATCH (n:N) RETURN count(*)") == [[0]]
    for query in ("BEGIN TRANSACTION", "CREATE (:N {id: 1})", "CREATE (:N {id: 2})", "COMMIT"):
        connection.execute(query)
    connection.close()
    connection.database.close()
    assert rows(database(path), "MATCH (n:N) RETURN count(*)") == [[2]]


@probe
def concurrent_writers():
    g = graph(*SCHEMA)
    other = kuzu.Connection(g.database)
    g.execute("BEGIN TRANSACTION")
    g.execute("CREATE (:N {id: 1})")
    second = "Only one write transaction at a time"
    refused(lambda: other.execute("CREATE (:N {id: 2})"), second)
    g.execute("COMMIT")
    other.execute("CREATE (:N {id: 2})")


@probe
def embedded():
    # The engine is a library inside this Python process.
    assert importlib.metadata.version("kuzu") == VERSION
    assert rows(graph(), "CALL db_version() RETURN *") == [[VERSION]]


@probe
def bulk_import():
    (folder / "n.csv").write_text("".join(f"{i},name{i}\n" for i in range(1000)))
    (folder / "r.csv").write_text("".join(f"{i},{i + 1},1\n" for i in range(999)))
    g = graph(*SCHEMA, f"COPY N FROM '{folder / 'n.csv'}'", f"COPY R FROM '{folder / 'r.csv'}'")
    assert rows(g, "MATCH (a:N)-[:R]->(b:N) RETURN count(*), max(b.name)") == [[999, "name999"]]


@probe
def export():
    target = folder / "exported"
    g = graph(*SCHEMA, "CREATE (:N {id: 1, name: 'Malmö'})-[:R {km: 7}]->(:N {id: 2})")
    g.execute(f"EXPORT DATABASE '{target}' (format='csv')")
    assert "Malmö" in (target / "N.csv").read_text()
    copy = graph(f"IMPORT DATABASE '{target}'")
    assert rows(copy, "MATCH (a:N)-[r:R]->(b:N) RETURN a.name, r.km, b.id") == [["Malmö", 7, 2]]


@probe
def query_plans():
    g = graph(*CHAIN)
    query = "MATCH (n:N) WHERE n.id > 3 RETURN n.id"
    plan = rows(g, f"EXPLAIN {query}")[0][0]
    assert "SCAN_NODE_TABLE" in plan and "FILTER" in plan, plan
    assert "NumOutputTuples: 2 " in rows(g, f"PROFILE {query}")[0][0]


@probe
def command_line():
    machine = platform.machine()
    release = f"https://github.com/kuzudb/kuzu/releases/download/v{VERSION}"
    archive = download(f"{release}/kuzu_cli-linux-{machine}.tar.gz", SHELLS[machine])
    with tarfile.open(archive) as packed:
        packed.extractall(archive.parent, filter="data")
    done = subprocess.run(
        [archive.parent / "kuzu", "-m", "csv", ":memory:"],
        input="CALL db_version() RETURN *;\nRETURN 40 + 2 AS n;\n",
        capture_output=True,
        text=True,
        timeout=60,
        env={"HOME": str(folder)},
    )
    assert VERSION in done.stdout and "42" in done.stdout.split(), done.stdout + done.stderr


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary)
        main("Kuzu", VERSION)
