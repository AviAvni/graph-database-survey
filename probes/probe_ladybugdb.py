# /// script
# requires-python = ">=3.12"
# dependencies = ["ladybug==0.24.1", "pyarrow==26.0.1"]
# ///
"""Confirms LadybugDB features by running them. LadybugDB is a library, so this runs it
in this process and downloads the Linux command-line shell and official extensions.
The algo extension also needs libarrow (from pyarrow), libnetworkit (from the icebug
release the extension is built against) and libgomp: uv run probes/probe_ladybugdb.py"""

import ctypes
import importlib.metadata
import platform
import secrets
import subprocess
import tarfile
import tempfile
from pathlib import Path

import ladybug
import pyarrow
from common import download, main, probe, refused

VERSION = "0.24.1"
# 0.24.1 downloads its extensions from the 0.24.0 folder of the extension server.
EXTENSIONS = "https://extension.ladybugdb.com/v0.24.0"
SHELLS = {
    "x86_64": "429bff2dde2e464f16a8fe3387bbff45df167cac3e900fa4b6263a04addaa27a",
    "aarch64": "e4e556bb1c6d42f470aeabe80a8208e9d68ec4623356e7c210bc90acd9e9f0a3",
}
CHECKSUMS = {
    "x86_64": {
        "platform": "linux_amd64",
        "icebug": "icebug-linux-x86_64.tar.gz",
        "icebug_sha": "c440fc7b8fa255147cf6e72d5cfdca7e9eb724339efb727a27d06b2c0bb0334f",
        "algo": "8dff3e089f378834f929856b61e360df2c80a1ecc38e89ec623ca7d1b96677dd",
        "vector": "b030b931feeab5091e785625add18f43a4bd155fb97a7110b44570f187c30d1a",
        "fts": "c336ccb9abe9897425f858a5b577e8b4cd25d27e8d52acc04bf265cff62af6d1",
        "gql": "d0847a1a85bf3dfac186e45ed7a95127a5da4807a006d15312efe5949a1bcf8b",
    },
    "aarch64": {
        "platform": "linux_arm64",
        "icebug": "icebug-linux-arm64.tar.gz",
        "icebug_sha": "88959965675bd4dc959c9cce35449fc4625fc3d422185926a3589152931b50e9",
        "algo": "25f0c6b316418e9816a26f4cfafeee3b354cd5a197059759303661f8af229556",
        "vector": "3162a9acde4a97c68456705156d22d2fd0aed9054409157cd3c44fd2c1922218",
        "fts": "7671e1a4e7b914848bca48173e709c2daee8fccd3f2e1d610beacc5e6f3e84a9",
        "gql": "ae61dcc2a9eaaf97d5d57e66bb72cf77f1d93bbe8da3fe5ef96a8addb6589399",
    },
}[platform.machine()]
folder: Path


def database(path: str = ":memory:", memory: int = 256) -> ladybug.Connection:
    return ladybug.Connection(ladybug.Database(path, buffer_pool_size=memory * 2**20))


def graph(*setup: str) -> ladybug.Connection:
    """A new in-memory database after running the setup queries."""
    new = database()
    for query in setup:
        new.execute(query)
    return new


def rows(on: ladybug.Connection, query: str) -> list[list]:
    return on.execute(query).get_all()


def load(on: ladybug.Connection, name: str) -> None:
    url = f"{EXTENSIONS}/{CHECKSUMS['platform']}/{name}/lib{name}.lbug_extension"
    on.execute(f"LOAD EXTENSION '{download(url, CHECKSUMS[name])}'")


def unpack(url: str, sha256: str) -> Path:
    archive = download(url, sha256)
    with tarfile.open(archive) as packed:
        packed.extractall(archive.parent, filter="data")
    return archive.parent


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
    refused(lambda: g.execute("CREATE (:N {id: 'one'})"), 'convert "one" to INT64')
    refused(lambda: g.execute("CREATE (:N {id: 1, age: 5})"), "Cannot find property age")
    refused(lambda: g.execute("CREATE (:Other {id: 1})"), "Table Other does not exist")
    # A graph created with ANY takes nodes without a schema.
    g.execute("CREATE GRAPH loose ANY")
    g.execute("USE GRAPH loose")
    g.execute("CREATE (:Other {id: 'one'})")
    assert rows(g, "MATCH (n:Other) RETURN count(*)") == [[1]]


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
    g.execute("CREATE CONSTRAINT one FOR (n:N) REQUIRE n.name IS UNIQUE")
    g.execute("CREATE (:N {id: 4, name: 'x'})")
    refused(lambda: g.execute("CREATE (:N {id: 5, name: 'x'})"), "Unique constraint one violated")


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
    # Nothing is there until the separate extension is installed and loaded.
    refused(lambda: g.execute("CALL page_rank('g') RETURN *"), "exists in the ALGO extension")
    ctypes.CDLL(f"{pyarrow.get_library_dirs()[0]}/libarrow.so.2600", mode=ctypes.RTLD_GLOBAL)
    release = "https://github.com/Ladybug-Memory/icebug/releases/download/13.6"
    icebug = unpack(f"{release}/{CHECKSUMS['icebug']}", CHECKSUMS["icebug_sha"])
    ctypes.CDLL(str(next(icebug.rglob("libnetworkit.so"))), mode=ctypes.RTLD_GLOBAL)
    load(g, "algo")
    ranks = rows(g, "CALL page_rank('g') RETURN node.id, rank ORDER BY rank DESC")
    assert ranks[0][0] == 5, ranks
    for algorithm, column in [("weakly_connected_components", "group_id"), ("louvain", None)]:
        column = column or "louvain_id"
        query = f"CALL {algorithm}('g') RETURN node.id, {column} ORDER BY node.id"
        groups = dict(rows(g, query))
        assert groups[1] == groups[2] != groups[9], groups
    query = "CALL strongly_connected_components('g') RETURN count(DISTINCT group_id)"
    assert rows(g, query) == [[6]]


def documents() -> ladybug.Connection:
    g = graph(
        "CREATE NODE TABLE D(id INT64 PRIMARY KEY, v FLOAT[2], t STRING)",
        "CREATE REL TABLE ABOUT(FROM D TO D)",
        "CREATE (:D {id: 1, v: [1.0, 0.0], t: 'one graph among many other words'}),"
        " (:D {id: 2, v: [0.0, 9.0], t: 'graph databases store a graph'}),"
        " (:D {id: 3, v: [5.0, 5.0], t: 'cooking'})",
        "MATCH (a:D {id: 1}), (b:D {id: 3}) CREATE (a)-[:ABOUT]->(b)",
    )
    load(g, "vector")
    g.execute("CALL CREATE_VECTOR_INDEX('D', 'near', 'v', metric := 'l2')")
    return g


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
    load(g, "fts")
    g.execute("CALL CREATE_FTS_INDEX('D', 'words', ['t'])")
    query = "CALL QUERY_FTS_INDEX('D', 'words', 'graphs') RETURN node.id ORDER BY score DESC"
    # "graphs" finds "graph" through stemming, and the text with two of them ranks first.
    assert rows(g, query) == [[2], [1]]


@probe
def property_indexes():
    g = graph("CALL enable_default_hash_index=false", *SCHEMA)
    # A range index on the primary key works, but no other property can be indexed.
    g.execute("CREATE ART INDEX ids FOR (n:N) ON (n.id)")
    g.execute("UNWIND range(1, 1000) AS i CREATE (:N {id: i})")
    assert rows(g, "MATCH (n:N) WHERE n.id > 998 RETURN n.id ORDER BY n.id") == [[999], [1000]]
    other = "CREATE INDEX names FOR (n:N) ON (n.name)"
    refused(lambda: g.execute(other), "only on node primary keys")


@probe
def gql():
    g = graph(*SCHEMA)
    load(g, "gql")
    g.execute("CALL GQL(\"INSERT (:N {id: 1, name: 'a'})-[:R {km: 1}]->(:N {id: 2})\")")
    query = 'CALL GQL("MATCH (a:N)-[:R]->{1,3}(b:N) FILTER a.id = 1 RETURN b.id")'
    assert rows(g, query) == [[2]]
    # It is a translation to Cypher that rejects part of the standard.
    chained = 'CALL GQL("MATCH (n:N) RETURN n.id NEXT RETURN 1")'
    refused(lambda: g.execute(chained), "GQL feature not supported")


@probe
def on_disk():
    # 100,000 nodes of 2 KB of random text: over three times the buffer pool given to the reader.
    path, texts = folder / "big", folder / "big.csv"
    with texts.open("w") as file:
        file.writelines(f"{i},{secrets.token_hex(1024)}\n" for i in range(100_000))
    writer = database(str(path), memory=1024)
    writer.execute("CREATE NODE TABLE B(id INT64 PRIMARY KEY, t STRING)")
    writer.execute(f"COPY B FROM '{texts}'")
    writer.close()
    writer.database.close()
    assert path.stat().st_size > 3 * 64 * 2**20, path.stat().st_size
    reader = database(str(path), memory=64)
    query = "MATCH (b:B) RETURN count(*), sum(size(b.t))"
    assert rows(reader, query) == [[100_000, 100_000 * 2048]]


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
    other = ladybug.Connection(g.database)
    # Both transactions have written before either one commits.
    g.execute("BEGIN TRANSACTION")
    g.execute("CREATE (:N {id: 1})")
    other.execute("BEGIN TRANSACTION")
    other.execute("CREATE (:N {id: 2})")
    g.execute("COMMIT")
    other.execute("COMMIT")
    assert rows(g, "MATCH (n:N) RETURN sum(n.id)") == [[3]]


@probe
def embedded():
    # The engine is a library inside this Python process.
    assert importlib.metadata.version("ladybug") == VERSION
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
    g.execute(f"EXPORT DATABASE '{target}'")
    assert (
        list(target.glob("*.parquet"))
        and "CREATE NODE TABLE" in (target / "schema.cypher").read_text()
    )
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
    release = f"https://github.com/LadybugDB/ladybug/releases/download/v{VERSION}"
    shell = unpack(f"{release}/lbug_cli-linux-{machine}.tar.gz", SHELLS[machine])
    done = subprocess.run(
        [shell / "lbug", "-m", "csv", ":memory:"],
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
        main("LadybugDB", VERSION)
