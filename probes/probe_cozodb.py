# /// script
# requires-python = ">=3.12"
# dependencies = ["pycozo[embedded,client]==0.7.6", "requests==2.32.5"]
# ///
"""Confirms CozoDB features by running them. The embedded engine comes from PyPI, the server is
the released program and runs on Linux only: uv run probes/probe_cozodb.py"""

import gzip
import importlib.metadata
import platform
import socket
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from functools import cache
from pathlib import Path

import requests
from common import download, main, probe, refused, wait_until
from pycozo.client import Client, QueryException

VERSION = "0.7.6"
SERVERS = {
    "x86_64": "38c51ed20c388a1132f555e340e03a03161f925b8ae4572062b9f1062f6a69e4",
    "aarch64": "2c4acf229ed4991516263780a73301f34da0e82ad8a1701cd230b2665e048705",
}
folder: Path


@cache
def program() -> Path:
    machine = platform.machine()
    release = "https://github.com/cozodb/cozo/releases/download/v0.7.6"
    url = f"{release}/cozo-{VERSION}-{machine}-unknown-linux-gnu.gz"
    packed = download(url, SERVERS[machine])
    path = packed.with_suffix("")
    path.write_bytes(gzip.decompress(packed.read_bytes()))
    path.chmod(0o755)
    return path


def graph(*setup: str, engine: str = "mem", path: str = "") -> Client:
    """A database after running the setup scripts. In memory unless an engine is given."""
    new = Client(engine, path, dataframe=False)
    for script in setup:
        new.run(script)
    return new


def rows(on: Client, script: str) -> list:
    return on.run(script)["rows"]


def explained(run):
    """The message of a CozoDB error names only the step. The cause is in its long form."""

    def wrapped():
        try:
            run()
        except QueryException as error:
            raise RuntimeError(repr(error)) from None

    return wrapped


def listening(port: int) -> bool:
    with socket.socket() as new:
        return new.connect_ex(("127.0.0.1", port)) == 0


@contextmanager
def serving(*options: object):
    """Runs `cozo server`. Gives the address of the server. The released 0.7.6 program listens
    on 127.0.0.1:3000 whatever -b and -P say."""
    assert not listening(3000), "port 3000 is taken"
    command = [program(), "server", *map(str, options)]
    running = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_until(lambda: listening(3000))
        yield "http://127.0.0.1:3000"
    finally:
        running.terminate()
        running.wait()


def query(address: str, script: str, headers: dict | None = None) -> requests.Response:
    body = {"script": script, "params": {}}
    return requests.post(f"{address}/text-query", json=body, headers=headers, timeout=10)


EDGES = (
    ":create e {a: Int, b: Int => w: Float}",
    "?[a, b, w] <- [[1, 2, 10.0], [1, 3, 1.0], [3, 2, 1.0], [2, 4, 1.0], [5, 6, 1.0]]"
    " :put e {a, b => w}",
)


@probe
def property_graph():
    # There are only relations. An edge may name nodes that do not exist.
    g = graph(*EDGES)
    assert rows(g, "?[w] := *e{a: 1, b: 2, w}") == [[10.0]]
    assert [row[0] for row in rows(g, "::relations")] == ["e"]
    refused(lambda: g.run("CREATE (:A {x: 1})-[:R {y: 2}]->(:B)"), "query parser")


@probe
def typed_schema():
    g = graph(":create city {id: Int => name: String}")
    g.run("?[id, name] <- [[1, 'Malmö']] :put city {id => name}")
    wrong = "?[id, name] <- [[2, 5]] :put city {id => name}"
    refused(explained(lambda: g.run(wrong)), "data coercion failed")


@probe
def constraints():
    g = graph(":create p {id: Int => name: String}")
    g.run("?[id, name] <- [[1, 'Ada']] :insert p {id => name}")
    again = "?[id, name] <- [[1, 'Bo']] :insert p {id => name}"
    refused(explained(lambda: g.run(again)), "exists in database")
    missing = "?[id] <- [[2]] :put p {id}"
    refused(lambda: g.run(missing), "required column name")


@probe
def nested_values():
    g = graph(":create a {id: Int => j: Json, l: [[Int]]}")
    g.run("?[id, j, l] <- [[1, {'m': [1, {'n': 2}]}, [[1], [2, 3]]]] :put a {id => j, l}")
    assert rows(g, "?[j, l] := *a{j, l}") == [[{"m": [1, {"n": 2}]}, [[1], [2, 3]]]]


@probe
def temporal_spatial():
    g = graph()
    for type_name in ("Date", "DateTime", "Point", "Geometry"):
        refused(lambda t=type_name: g.run(f":create t {{x: {t}}}"), "query parser")
    # Times are plain numbers.
    stamp = rows(g, "?[x] := x = parse_timestamp('2026-12-27T00:00:00Z')")[0][0]
    assert stamp == 1798329600.0


@probe
def opencypher():
    g = graph()
    refused(lambda: g.run("MATCH (n) RETURN n"), "query parser")
    refused(lambda: g.run("CREATE (:N {id: 1})"), "query parser")


@probe
def variable_length_paths():
    script = "r[b, d] := *e{a: 1, b}, d = 1\nr[b, d] := r[a, c], *e{a, b}, d = c + 1, c < 2\n"
    assert rows(graph(*EDGES), script + "?[b] := r[b, d]") == [[2], [3], [4]]


@probe
def shortest_paths():
    script = "s[] <- [[1]]\ng[] <- [[2]]\n?[s, g, d, p] <~ ShortestPathDijkstra(*e[], s[], g[])"
    assert rows(graph(*EDGES), script) == [[1, 2, 2.0, [1, 3, 2]]]


@probe
def user_functions():
    g = graph()
    g.register_fixed_rule("Double", 1, lambda inputs, options: [[2 * x] for [x] in inputs[0]])
    assert rows(g, "r[] <- [[1], [21]]\n?[x] <~ Double(r[])") == [[2], [42]]


@probe
def graph_algorithms():
    g = graph(*EDGES)
    ranks = dict(rows(g, "?[n, r] <~ PageRank(*e[a, b])"))
    assert ranks[4] > ranks[1]
    parts = dict(rows(g, "?[n, c] <~ ConnectedComponents(*e[a, b])"))
    assert parts[1] == parts[4] != parts[5] == parts[6]
    groups = {node: tuple(c) for c, node in rows(g, "?[c, n] <~ CommunityDetectionLouvain(*e[])")}
    assert set(groups) == {1, 2, 3, 4, 5, 6} and groups[1] != groups[5]


def vectors() -> Client:
    return graph(
        ":create v {k: Int => v: <F32; 2>}",
        "?[k, v] <- [[1, vec([1.0, 0.0])], [2, vec([0.0, 9.0])]] :put v {k => v}",
        "::hnsw create v:near {dim: 2, m: 16, dtype: F32, fields: [v], distance: L2,"
        " ef_construction: 50}",
    )


@probe
def vector_index():
    script = "?[k] := ~v:near{k | query: q, k: 1, ef: 20}, q = vec([1.0, 0.1])"
    assert rows(vectors(), script) == [[1]]
    assert "hnsw" in str(vectors().run("::explain { " + script + " }")).lower()


@probe
def graph_vector_queries():
    g = vectors()
    g.run(":create e {a: Int, b: String}")
    g.run("?[a, b] <- [[1, 'near'], [2, 'far']] :put e {a, b}")
    script = "?[b] := ~v:near{k | query: q, k: 1, ef: 20}, *e{a: k, b}, q = vec([1.0, 0.1])"
    assert rows(g, script) == [["near"]]


@probe
def full_text_index():
    g = graph(
        ":create d {id: Int => t: String}",
        "?[id, t] <- [[1, 'one graph among many other words'],"
        " [2, 'graph databases store a graph'], [3, 'cooking']] :put d {id => t}",
        "::fts create d:words {extractor: t, tokenizer: Simple, filters: [Lowercase]}",
    )
    script = "?[id, score] := ~d:words{id | query: 'GRAPH', k: 5, bind_score: score} :order -score"
    assert [row[0] for row in rows(g, script)] == [2, 1]


@probe
def property_indexes():
    g = graph(*EDGES)
    plan = "::explain { ?[a] := *e{a, b: 4} }"
    # The key is (a, b), so looking up by b reads the whole relation.
    assert "stored_prefix_join" not in str(rows(g, plan))
    g.run("::index create e:rev {b, a}")
    assert ":e:rev" in str(rows(g, plan)) and "stored_prefix_join" in str(rows(g, plan))
    assert rows(g, "?[a, b] := *e:rev{b, a}, b >= 4") == [[2, 4], [5, 6]]


@probe
def time_travel():
    g = graph(
        ":create h {k: Int, at: Validity => v: String}",
        "?[k, at, v] <- [[1, [100, true], 'old'], [1, [200, true], 'new']] :put h {k, at => v}",
    )
    assert rows(g, "?[v] := *h{k: 1, v @ 150}") == [["old"]]
    assert rows(g, "?[v] := *h{k: 1, v @ 250}") == [["new"]]


@probe
def acid():
    path = str(folder / "acid.db")
    g = graph(":create t {k: Int}", engine="sqlite", path=path)
    undone = g.multi_transact(write=True)
    undone.run("?[k] <- [[1]] :put t {k}")
    undone.run("?[k] <- [[2]] :put t {k}")
    undone.abort()
    assert rows(g, "?[k] := *t{k}") == []
    kept = g.multi_transact(write=True)
    kept.run("?[k] <- [[3]] :put t {k}")
    kept.run("?[k] <- [[4]] :put t {k}")
    kept.commit()
    g.close()
    assert rows(graph(engine="sqlite", path=path), "?[k] := *t{k}") == [[3], [4]]
    # Not durable by default: the server keeps its data in memory.
    with serving() as address:
        assert query(address, ":create gone {k: Int}").json()["ok"]
    with serving() as address:
        assert query(address, "::relations").json()["rows"] == []


@probe
def concurrent_writers():
    g = graph(":create t {k: Int}", engine="rocksdb", path=str(folder / "writers"))
    # Both transactions have written before either one commits.
    first, second = g.multi_transact(write=True), g.multi_transact(write=True)
    first.run("?[k] <- [[1]] :put t {k}")
    second.run("?[k] <- [[2]] :put t {k}")
    first.commit()
    second.commit()
    assert rows(g, "?[k] := *t{k}") == [[1], [2]]


@probe
def change_stream():
    g = graph(":create t {k: Int}")
    seen = []
    g.register_callback("t", lambda op, new, old: seen.append((op, new)))
    g.run("?[k] <- [[7]] :put t {k}")
    wait_until(lambda: seen == [("Put", [[7]])])


@probe
def query_plans():
    plan = graph(*EDGES).run("::explain { ?[b] := *e{a: 1, b} }")
    assert "op" in plan["headers"] and any("stored_prefix_join" in row for row in plan["rows"])


@probe
def in_memory():
    assert rows(graph(*EDGES), "?[count(a)] := *e{a}") == [[5]]
    # A second in-memory database starts empty: nothing was written anywhere.
    assert rows(graph(), "::relations") == []


@probe
def on_disk():
    for engine in ("sqlite", "rocksdb"):
        path = str(folder / f"disk-{engine}")
        graph(*EDGES, engine=engine, path=path).close()
        assert rows(graph(engine=engine, path=path), "?[count(a)] := *e{a}") == [[5]]


@probe
def online_backup():
    live = graph(":create w {i: Int}", engine="sqlite", path=str(folder / "live.db"))
    stop, written = threading.Event(), [0]

    def write():
        while not stop.is_set():
            live.run(f"?[i] <- [[{written[0]}]] :put w {{i}}")
            written[0] += 1

    writer = threading.Thread(target=write)
    writer.start()
    try:
        wait_until(lambda: written[0] > 50)
        before = written[0]
        live.backup(str(folder / "backup.db"))
        wait_until(lambda: written[0] > before)
    finally:
        stop.set()
        writer.join()
    copy = graph()
    copy.restore(str(folder / "backup.db"))
    # The copy holds every write up to one moment, and nothing after it.
    [[count, last]] = rows(copy, "?[count(i), max(i)] := *w{i}")
    assert before <= count < written[0] and last == count - 1


@probe
def bulk_import():
    file = folder / "people.csv"
    file.write_text("id,name\n1,Ada\n2,Bo\n")
    g = graph(":create p {id: Int => name: String}")
    g.run(
        f"r[i, n] <~ CsvReader(url: 'file://{file}', types: ['Int', 'String'], has_headers: true)\n"
        "?[id, name] := r[id, name] :put p {id => name}"
    )
    assert rows(g, "?[id, name] := *p{id, name}") == [[1, "Ada"], [2, "Bo"]]


@probe
def export():
    data = graph(*EDGES).export_relations(["e"])
    assert data["e"]["headers"] == ["a", "b", "w"] and len(data["e"]["rows"]) == 5
    with serving() as address:
        assert query(address, ":create t {k: Int}").json()["ok"]
        assert query(address, "?[k] <- [[7]] :put t {k}").json()["ok"]
        reply = requests.get(f"{address}/export/t", timeout=10).json()
        assert reply["data"]["t"]["rows"] == [[7]]


@probe
def embedded():
    # The engine is a library inside this Python process.
    assert importlib.metadata.version("cozo-embedded") == VERSION
    assert rows(graph(), "?[x] := x = 40 + 2") == [[42]]


@probe
def server():
    # It ignores the address and port it is given, so other machines cannot reach it.
    with serving("--path", folder / "server", "-b", "0.0.0.0", "-P", "9998") as address:
        assert address.endswith(":3000") and query(address, "?[x] := x = 1").status_code == 401
        refused(lambda: requests.get("http://127.0.0.1:9998", timeout=10), "refused")


@probe
def http_api():
    with serving() as address:
        client = Client("http", "", options={"host": address}, dataframe=False)
        assert rows(client, "?[x] := x = 40 + 2") == [[42]]
        assert query(address, "nonsense").json()["ok"] is False


@probe
def command_line():
    done = subprocess.run(
        [program(), "repl"],
        input="?[x] := x = 40 + 2\n",
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "42" in done.stdout, done.stdout + done.stderr


@probe
def authentication():
    # Any -b value but 127.0.0.1 counts as remote. It still listens on this machine only.
    path = folder / "auth"
    with serving("--path", path, "-b", "127.0.0.2") as address:
        assert query(address, "?[x] := x = 1").status_code == 401
        token = Path(f"{path}.mem.cozo_auth").read_text()
        assert query(address, "?[x] := x = 1", {"x-cozo-auth": token}).status_code == 200
    # On the default address nothing is asked: there are no user accounts.
    with serving() as address:
        assert query(address, "?[x] := x = 1").status_code == 200


@probe
def role_based_access():
    path = folder / "tokens.db"
    graph(
        ":create tokens {token: String => mutable: Bool}",
        "?[token, mutable] <- [['reader', false], ['writer', true]] :put tokens {token => mutable}",
        engine="sqlite",
        path=str(path),
    ).close()
    options = ["-e", "sqlite", "--path", path, "--token-table", "tokens"]
    with serving(*options, "-b", "127.0.0.2") as address:
        reader, writer = ({"Authorization": f"Bearer {name}"} for name in ("reader", "writer"))
        assert query(address, "?[x] := x = 1", reader).json()["ok"]
        denied = query(address, ":create t {k: Int}", reader).json()
        assert not denied["ok"] and "read-only" in denied["message"].lower(), denied
        assert query(address, ":create t {k: Int}", writer).json()["ok"]


@probe
def encryption_in_transit():
    with serving() as address:
        assert query(address, "?[x] := x = 1").ok
        secure = address.replace("http://", "https://")
        refused(lambda: requests.get(secure, timeout=10), "SSL")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary)
        main("CozoDB", VERSION)
