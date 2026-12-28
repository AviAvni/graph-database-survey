# /// script
# requires-python = ">=3.12"
# dependencies = ["nodejs-wheel-binaries==24.19.0"]
# ///
"""Confirms SparrowDB features by running them. Uses the released Node.js package and command,
whose Linux builds are for x86-64 only: uv run probes/probe_sparrowdb.py"""

import itertools
import json
import subprocess
import tarfile
import tempfile
from functools import cache, partial
from pathlib import Path

import nodejs_wheel
from common import download, main, probe, refused

VERSION = "0.1.27"
RELEASE = f"https://github.com/ryaker/SparrowDB/releases/download/v{VERSION}"
NODE = Path(nodejs_wheel.__file__).parent / "bin" / "node"
# Calls the Node.js package: one request and one reply per line.
BRIDGE = """
const { SparrowDB } = require(process.argv[1])
const held = []
require('readline').createInterface({ input: process.stdin }).on('line', line => {
  const [target, method, args] = JSON.parse(line)
  let reply
  try {
    const on = target === null ? SparrowDB : held[target]
    const given = args.map(a => (a && a.f32 ? new Float32Array(a.f32) : a))
    const out = on[method](...given)
    const object = out && ['SparrowDB', 'WriteTx'].includes(out.constructor.name)
    reply = object ? { handle: held.push(out) - 1 } : { value: out ?? null }
  } catch (error) {
    reply = { error: error.message }
  }
  console.log(JSON.stringify(reply))
})
"""
names = (f"probe{i}" for i in itertools.count())
folder: Path


def unpacked(url: str, sha256: str) -> Path:
    archive = download(url, sha256)
    with tarfile.open(archive) as packed:
        packed.extractall(archive.parent, filter="data")
    return archive.parent


@cache
def bridge() -> subprocess.Popen:
    url = f"https://registry.npmjs.org/sparrowdb/-/sparrowdb-{VERSION}.tgz"
    package = unpacked(url, "297f1ff6bd154acd87a95162150acdf6ec20ec14cd35318092a79ad25708214e")
    command = [NODE, "-e", BRIDGE, package / "package"]
    return subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)


@cache
def program() -> Path:
    url = f"{RELEASE}/sparrowdb-{VERSION}-linux-x86_64.tar.gz"
    found = unpacked(url, "8d1ab9f1aa3c5f3809ea6530d6f4e342754fb3a5bbc2c470e0b3176a073b4b38")
    return found / "sparrowdb"


class Held:
    """An object of the Node.js package."""

    def __init__(self, handle: int | None):
        self.handle = handle

    def __getattr__(self, method: str):
        def call(*args: object):
            process = bridge()
            process.stdin.write(json.dumps([self.handle, method, args]) + "\n")
            process.stdin.flush()
            reply = json.loads(process.stdout.readline())
            if "error" in reply:
                raise RuntimeError(reply["error"])
            return Held(reply["handle"]) if "handle" in reply else reply["value"]

        return call


SparrowDB = Held(None)


def graph(*setup: str, path: Path | None = None) -> Held:
    """A database, new unless a path is given, after running the setup queries."""
    new = SparrowDB.open(str(path or folder / next(names)))
    for query in setup:
        new.execute(query)
    return new


def rows(on: Held, query: str) -> list[list]:
    # Columns come back in no fixed order, so they are sorted by name.
    return [[row[name] for name in sorted(row)] for row in on.execute(query)["rows"]]


def chain() -> Held:
    """Nodes 1 to 4, each linked to the next."""
    links = [
        f"MATCH (a:N {{i: {i}}}), (b:N {{i: {i + 1}}}) CREATE (a)-[:R]->(b)" for i in (1, 2, 3)
    ]
    return graph(*(f"CREATE (:N {{i: {i}}})" for i in (1, 2, 3, 4)), *links)


def command(*arguments: object, stdin: str = "") -> str:
    done = subprocess.run(
        [program(), *map(str, arguments)], input=stdin, capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr or done.stdout
    return done.stdout


@probe
def property_graph():
    g = graph(
        "CREATE (:A {x: 1})",
        "CREATE (:B)",
        "MATCH (a:A), (b:B) CREATE (a)-[:R {y: 2}]->(b)",
    )
    assert rows(g, "MATCH (a:A)-[r:R]->(:B) RETURN a.x, r.y") == [[1, 2]]


@probe
def constraints():
    g = graph("CREATE CONSTRAINT ON (n:P) ASSERT n.id IS UNIQUE", "CREATE (:P {id: 1})")
    refused(lambda: g.execute("CREATE (:P {id: 1})"), "UNIQUE constraint violation")
    required = "CREATE CONSTRAINT ON (n:P) ASSERT n.id IS NOT NULL"
    refused(lambda: g.execute(required), "expected UNIQUE")


@probe
def nested_values():
    g = graph()
    for value in ([1, 2], {"a": 1}):
        write = partial(g.executeWithParams, "CREATE (:A {v: $v})", {"v": value})
        refused(write, "cannot be written as a property value")


@probe
def temporal_spatial():
    g = graph("CREATE (:A {i: 1})")
    # datetime() is only a number of milliseconds.
    [[now]] = rows(g, "MATCH (a:A) RETURN datetime()")
    assert isinstance(now, int) and now > 1_700_000_000_000
    refused(lambda: g.execute("CREATE (:A {d: date('2026-12-27')})"), "must be a literal value")
    refused(lambda: g.execute("CREATE (:A {p: point({x: 1, y: 2})})"), "LBrace")


@probe
def opencypher():
    g = chain()
    query = "MATCH (n:N) WITH n.i AS i WHERE i > 2 RETURN i ORDER BY i DESC"
    assert rows(g, query) == [[4], [3]]
    # A list literal is ordinary openCypher.
    refused(lambda: g.execute("CREATE (:N {l: [1, 2]})"), "must be a literal value")


@probe
def variable_length_paths():
    query = "MATCH (:N {i: 1})-[:R*1..3]->(b) RETURN b.i ORDER BY b.i"
    assert rows(chain(), query) == [[2], [3], [4]]


@probe
def shortest_paths():
    g = chain()
    query = "MATCH (a:N {i: 1}), (b:N {i: 4}) RETURN shortestPath((a)-[:R*]->(b))"
    assert rows(g, query) == [[3]]
    # A heavy direct road still counts as one step, and only the length comes back.
    g.execute("MATCH (a:N {i: 1}), (b:N {i: 4}) CREATE (a)-[:R {km: 100}]->(b)")
    assert rows(g, query) == [[1]]
    path = "MATCH p = shortestPath((a:N {i: 1})-[:R*]->(b:N {i: 4})) RETURN p"
    refused(lambda: g.execute(path), "invalid argument")


@probe
def graph_algorithms():
    g = chain()
    for name in ("gds.pageRank", "algo.pageRank", "algo.connectedComponents", "algo.louvain"):
        refused(lambda n=name: g.execute(f"CALL {n}()"), "unknown procedure")


@probe
def vector_index():
    path = folder / next(names)
    g = graph(path=path)
    g.createVectorIndex("D", "v", 2, "euclidean")
    for key, vector in (("a", [1.0, 0.0]), ("b", [0.0, 9.0]), ("c", [1.0, 0.1])):
        g.execute(f"CREATE (:D {{id: '{key}'}})")
        g.addToVectorIndex("D", "v", key, {"f32": vector})
    assert (path / "vector_indexes" / "hnsw_D_v.bin").is_file()
    hits = g.vectorSearch("D", "v", {"f32": [1.0, 0.1]}, 3)
    [[third]] = rows(g, "MATCH (d:D {id: 'c'}) RETURN id(d)")
    assert int(hits[0]["id"]) == third and len(hits) == 3, hits


@probe
def full_text_index():
    g = graph()
    g.createFulltextIndex("D", "t")
    for text in ("one graph among many other words", "graph databases store a graph", "cooking"):
        g.execute(f"CREATE (:D {{t: '{text}'}})")
    hits = g.fulltextSearch("D", "t", "graph", 5)
    # The document that says "graph" twice ranks first, and the third is not found.
    assert [hit["id"] for hit in hits] == ["1", "0"] and hits[0]["score"] > hits[1]["score"], hits


@probe
def concurrent_writers():
    g = graph()
    first = g.beginWrite()
    refused(g.beginWrite, "writer busy")
    refused(lambda: g.execute("CREATE (:W)"), "writer busy")
    first.rollback()
    g.execute("CREATE (:W)")


@probe
def on_disk():
    # Written by one process, then read by two that start afterwards.
    path = folder / next(names)
    command("query", "--db", path, "CREATE (:N {i: 7})")
    assert json.loads(command("info", "--db", path))["node_count"] == 1
    assert rows(graph(path=path), "MATCH (n:N) RETURN n.i") == [[7]]


@probe
def in_memory():
    # The name SQLite uses for memory is only a folder name here.
    path = folder / ":memory:"
    graph("CREATE (:N)", path=path)
    assert (path / "catalog.tlv").is_file()


@probe
def embedded():
    # The engine is a native module inside the Node.js process, with no other process.
    assert rows(graph("CREATE (:N {i: 42})"), "MATCH (n:N) RETURN n.i") == [[42]]
    pid = bridge().pid
    assert "sparrowdb.linux-x64-gnu.node" in Path(f"/proc/{pid}/maps").read_text()
    assert not Path(f"/proc/{pid}/task/{pid}/children").read_text().strip()


@probe
def command_line():
    assert VERSION in command("--version")
    path = folder / next(names)
    command("query", "--db", path, "CREATE (:N {i: 42})")
    reply = json.loads(command("query", "--db", path, "MATCH (n:N) RETURN n.i"))
    assert reply["rows"] == [{"n.i": 42}]


@probe
def bulk_import():
    nodes, edges, path = folder / "nodes.csv", folder / "edges.csv", folder / next(names)
    nodes.write_text("id,name\n1,Ada\n2,Bo\n")
    edges.write_text("src_id,dst_id\n1,2\n")
    labels = ["--node-label", "P", "--src-label", "P", "--dst-label", "P", "--rel-type", "KNOWS"]
    command("bulk-import", "--db", path, "--nodes", nodes, "--edges", edges, *labels)
    query = "MATCH (a:P)-[:KNOWS]->(b:P) RETURN a.name, b.name"
    reply = json.loads(command("query", "--db", path, query))
    assert reply["rows"] == [{"a.name": "Ada", "b.name": "Bo"}]


@probe
def encryption_at_rest():
    text = "findme-secret-text-value"
    request = json.dumps({"id": "1", "cypher": f"CREATE (:S {{v: '{text}'}})"}) + "\n"

    def holding(path: Path) -> list[str]:
        files = [file for file in path.rglob("*") if file.is_file()]
        return sorted(file.name for file in files if text.encode() in file.read_bytes())

    plain, secret = folder / next(names), folder / next(names)
    command("serve", "--db", plain, stdin=request)
    command("serve", "--db", secret, "--key", "11" * 32, stdin=request)
    log = "segment-00000000000000000000.wal"
    assert log in holding(plain)
    # The log is encrypted, the column files are not.
    assert holding(secret) == ["strings.bin"], holding(secret)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary)
        main("SparrowDB", VERSION)
