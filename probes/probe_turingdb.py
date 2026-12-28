# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Confirms TuringDB features by running them. Needs Docker: uv run probes/probe_turingdb.py

Everything runs inside the published image, which carries the turingdb Python package."""

import itertools
import json
import socket
import struct
import subprocess
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager

from common import container, main, probe, refused, wait_until

VERSION = "3.1"
IMAGE = (
    f"turingdbai/turingdb:{VERSION}@sha256:"
    "2f4fd95ecdad5b937b16ef4f23bb653948dd462519a944f52081c9fd369c9d3c"
)
# An idle server holds about 2 GB, so the 2 GB that common.container allows is not enough.
MEMORY = ("--memory", "4g")
DATA = "/home/ubuntu/.turing/data"
# The server, and the proxy and files of the web interface.
SERVE = 'serve -s "$TURINGDB_VIS_DIR" -l "tcp://127.0.0.1:$TURINGDB_VIS_PORT" >/tmp/ui.log 2>&1 &'
RUNNER = """
import json, sys
from turingdb import TuringDB
job = json.load(sys.stdin)
client = TuringDB(**job["client"])
results = []
try:
    for step in job["steps"]:
        method, *arguments = ["query", step] if isinstance(step, str) else step
        value = getattr(client, method)(*arguments)
        if hasattr(value, "to_json"):
            value = json.loads(value.to_json(orient="values", date_format="iso"))
        results.append(value)
except Exception as error:
    sys.exit(str(error))
print("\\nRESULT", json.dumps(results))
"""
names = (f"probe{i}" for i in itertools.count())
server_id: str
ports: dict[int, int] = {}


def inside(name: str, *command: str, text: str | None = None) -> str:
    run = ["docker", "exec", "-i", name, *command]
    done = subprocess.run(run, input=text, capture_output=True, text=True)
    if done.returncode:
        raise RuntimeError(done.stderr or done.stdout)
    return done.stdout


def run(*steps: object, on: str = "", **client: object) -> list:
    """Runs queries and client calls in one session. Gives the result of each."""
    job = json.dumps({"client": client, "steps": steps})
    output = inside(on or server_id, "python3", "-c", RUNNER, text=job)
    return json.loads(output.rsplit("\nRESULT ", 1)[1])


def published(name: str, port: int) -> int:
    listing = ["docker", "port", name, str(port)]
    text = subprocess.run(listing, check=True, capture_output=True, text=True).stdout
    return int(text.split()[0].rsplit(":", 1)[1])


@contextmanager
def turingdb(flags: str = "", *options: str) -> Iterator[str]:
    """A container with a running server. Gives its id."""
    start = f"{SERVE} turingdb start -demon -i 0.0.0.0 -ui {flags} && exec sleep infinity"
    publish = (*MEMORY, "-p", "127.0.0.1::8080", "--entrypoint", "bash", *options)
    with container(IMAGE, 6666, *publish, command=("-c", start)) as (name, _):
        wait_until(lambda: run("LIST GRAPH", on=name, token=token_of(options)), 60)
        yield name


def token_of(options: tuple[str, ...]) -> str | None:
    found = [o.split("=", 1)[1] for o in options if o.startswith("TURINGDB_AUTH_TOKEN=")]
    return found[0] if found else None


def write(*queries: str) -> list:
    """Steps that make the queries in one change and submit it to the main graph."""
    return [["new_change"], *queries, "CHANGE SUBMIT", ["checkout"]]


class Graph:
    """A new graph after running the setup queries, each committed so the next can see it."""

    def __init__(self, *setup: str):
        self.name = next(names)
        run(f"CREATE GRAPH {self.name}")
        if setup:
            self(*write(*[step for query in setup for step in (query, "COMMIT")]))

    def __call__(self, *steps: object) -> list:
        return run(["set_graph", self.name], *steps)[1:]

    def rows(self, query: str) -> list:
        return self(query)[0]

    def plan(self, query: str) -> str:
        return str(self.rows("EXPLAIN (db) " + query))


@probe
def property_graph():
    g = Graph("CREATE (:A {x: 1})-[:R {y: 2}]->(:B)")
    assert g.rows("MATCH (a:A)-[r:R]->(:B) RETURN a.x, r.y") == [[1, 2]]
    refused(lambda: g(["new_change"], "CREATE (:A)-[]->(:B)"), "edge type")


@probe
def typed_schema():
    g = Graph("CREATE (:A {x: 1})")
    # One name has one type over all labels, taken from what was written first.
    refused(lambda: g(["new_change"], "CREATE (:Other {x: 'text'})"), "incompatible")
    # A type cannot be declared: the grammar of CREATE CONSTRAINT only goes on with UNIQUE.
    declare = "CREATE CONSTRAINT c FOR (a:A) REQUIRE a.y IS :: STRING"
    refused(lambda: g(declare), "expecting UNIQUE")


@probe
def constraints():
    g = Graph("CREATE (:P {id: 1})")
    unique = "CREATE CONSTRAINT c FOR (p:P) REQUIRE p.id IS UNIQUE"
    refused(lambda: g(["new_change"], unique), "not implemented")
    g(*write("CREATE (:P {id: 1})"))
    assert g.rows("MATCH (p:P) WHERE p.id = 1 RETURN count(p)") == [[2]]


@probe
def nested_values():
    g = Graph("CREATE (:A {list: [1, [2, 3]], map: {x: {y: [1]}}})")
    assert g.rows("MATCH (a:A) RETURN a.list, a.map") == [[[1, [2, 3]], {"x": {"y": [1]}}]]


@probe
def temporal_spatial():
    g = Graph(
        "CREATE (:A {d: datetime('2026-12-27T10:00:00Z'), p: point({latitude: 32, longitude: 34})})"
    )
    query = "MATCH (a:A) RETURN a.d.year, point.distance(a.p, point({latitude: 33, longitude: 34}))"
    year, meters = g.rows(query)[0]
    assert year == 2026 and 110_000 < meters < 112_500


@probe
def opencypher():
    g = Graph("UNWIND range(1, 4) AS i MERGE (:N {id: i})", "MATCH (n:N {id: 4}) DELETE n")
    query = "MATCH (n:N) WITH n ORDER BY n.id DESC RETURN collect(n.id), sum(n.id)"
    assert g.rows(query) == [[[3, 2, 1], 6]]
    # Part of the language is missing, for one regular expressions.
    refused(lambda: g("MATCH (n:N) WHERE n.id =~ 'a' RETURN n"), "syntax error")


CHAIN = (
    "UNWIND range(1, 5) AS i CREATE (:N {id: i})",
    "MATCH (a:N), (b:N) WHERE b.id = a.id + 1 CREATE (a)-[:R]->(b)",
)


@probe
def variable_length_paths():
    query = "MATCH (:N {id: 1})-[:R*1..3]->(b) RETURN b.id ORDER BY b.id"
    assert Graph(*CHAIN).rows(query) == [[2], [3], [4]]


@probe
def shortest_paths():
    # The direct road is longer than the detour.
    roads = Graph(
        "CREATE (a:N {id: 1})-[:R {km: 10}]->(b:N {id: 2}),"
        " (a)-[:R {km: 1}]->(:N {id: 3})-[:R {km: 1}]->(b)"
    )
    query = "MATCH (a:N {id: 1}), (b:N {id: 2}) shortestPath(a, b, km, dist, path)"
    [[distance, path]] = roads.rows(query + " RETURN dist, path")
    assert distance == 2 and len(path) == 5, (distance, path)


@probe
def graph_algorithms():
    listed = [row[0] for row in Graph().rows("CALL db.procedures()")]
    assert listed and all(name.startswith(("db.", "gnn.")) for name in listed), listed
    for word in ("rank", "component", "between", "louvain"):
        assert not [name for name in listed if word in name.lower()], listed
    refused(lambda: Graph().rows("CALL algo.pageRank()"), "does not exist")


def vectors() -> tuple[Graph, str]:
    """Indexes two vectors under node ids. Gives the search for the one nearest to (0, 8)."""
    g = Graph(
        "CREATE (:D {id: 1})-[:R]->(:X {name: 'first'}), (:D {id: 2})-[:R]->(:X {name: 'second'})"
    )
    index = f"index_{g.name}"
    nodes = g.rows("MATCH (d:D) RETURN id(d), d.id ORDER BY d.id")
    lines = "".join(
        f"{node},{v}\n" for (node, _), v in zip(nodes, ("1.0,0.0", "0.0,9.0"), strict=True)
    )
    inside(server_id, "tee", f"{DATA}/{index}.csv", text=lines)
    create = f"CREATE VECTOR INDEX {index} WITH DIMENSION 2 METRIC EUCLID TYPE HNSW"
    g(create, f'LOAD VECTOR FROM "{index}.csv" IN {index}')
    return g, f"VECTOR SEARCH IN {index} FOR 1 (0.0, 8.0) YIELD ids AS d "


@probe
def vector_index():
    g, search = vectors()
    assert g.rows(search + "RETURN d.id") == [[2]]


@probe
def graph_vector_queries():
    g, search = vectors()
    assert g.rows(search + "MATCH (d)-[:R]->(x) RETURN x.name") == [["second"]]


@probe
def full_text_index():
    g = Graph(
        "CREATE (:D {t: 'one Graph among many other words'}),"
        " (:D {t: 'graph graph graph'}), (:D {t: 'cooking'})"
    )
    # A substring search that ignores case. It gives no score, and keeps the order of the ids.
    found = g.rows("CALL db.listNodes(['D'], {t: 'graph'}, 0, 10)")
    assert [json.loads(row[2])["t"][:9] for row in found] == ["one Graph", "graph gra"], found
    assert all(len(row) == 3 for row in found)
    create = "CREATE FULLTEXT INDEX words FOR (d:D) ON EACH [d.t]"
    refused(lambda: g(create), "syntax error")


@probe
def property_indexes():
    g = Graph("UNWIND range(1, 100) AS i CREATE (:N {id: i})")
    queries = [f"MATCH (n:N) WHERE n.id {test} RETURN n" for test in ("= 50", "> 90")]
    before = [g.plan(query) for query in queries]
    g(*write("CREATE INDEX ids FOR (n) ON n.id"))
    assert "ids" in str(g.rows("CALL db.showIndexes()"))
    # The index exists, and the plans are what they were: a range still reads every node.
    assert [g.plan(query) for query in queries] == before
    assert "scan_nodes_by_label" in before[1] and "db.filter" in before[1], before[1]


@probe
def query_plans():
    g = Graph("CREATE (:N)")
    assert "scan_nodes_by_label" in g.plan("MATCH (n:N) RETURN n")


@probe
def acid():
    with turingdb() as name:
        count = "MATCH (t:T) RETURN count(t)"
        # A change that is given up leaves nothing behind.
        steps = [["new_change"], "CREATE (:T)", "COMMIT", "CHANGE DELETE", ["checkout"], count]
        assert run(["new_change"], "CREATE (:T)", "CHANGE DELETE", on=name)
        assert run(*steps, on=name)[-1] == [[0]]
        # Kill the server: the submitted change is there, the open one is not.
        run(*write("CREATE (:T)", "CREATE (:T)"), on=name)
        run(["new_change"], "CREATE (:T)", "COMMIT", on=name)
        restart(name)
        assert run(count, on=name) == [[[2]]]


def restart(name: str) -> None:
    command = ["docker", "restart", "--signal", "KILL", name]
    subprocess.run(command, check=True, capture_output=True)
    wait_until(lambda: run("LIST GRAPH", on=name), 60)


@probe
def isolation_level():
    g = Graph("CREATE (:Seed)")
    count = "MATCH (n:N) RETURN count(n)"
    [reader, before] = g(["new_change"], count)
    g(*write("CREATE (:N)"))
    # The change still reads the graph as it was when it was opened.
    assert g(["set_change", reader], count)[-1] == before == [[0]]
    assert g.rows(count) == [[1]]


@probe
def concurrent_writers():
    g = Graph("CREATE (:S {id: 1}), (:S {id: 2})")
    change = "MATCH (s:S {{id: {}}}) SET s.v = {}"
    first, _ = g(["new_change"], change.format(1, 1))
    second, _ = g(["new_change"], change.format(2, 2))
    third, _ = g(["new_change"], change.format(1, 3))
    g(["set_change", first], "CHANGE SUBMIT")
    g(["set_change", second], "CHANGE SUBMIT")
    # The third change edited the same node as the first.
    refused(lambda: g(["set_change", third], "CHANGE SUBMIT"), "modified on main")
    assert g.rows("MATCH (s:S) RETURN sum(s.v)") == [[3]]


@probe
def branching():
    g = Graph("CREATE (:N)")
    count = "MATCH (n:N) RETURN count(n)"
    branch, _, _, on_branch = g(["new_change"], "CREATE (:N)", "COMMIT", count)
    assert on_branch == [[2]] and g.rows(count) == [[1]]
    other = g(["new_change"], count)[-1]
    assert other == [[1]]
    assert g(["set_change", branch], count)[-1] == [[2]]


@probe
def time_travel():
    g = Graph("CREATE (:N {v: 1})")
    head = g.rows("CALL db.history()")[0][0].removesuffix("(HEAD)")
    g(*write("MATCH (n:N) SET n.v = 2"))
    read = "MATCH (n:N) RETURN n.v"
    assert g.rows(read) == [[2]]
    assert g(["checkout", "main", head], read)[-1] == [[1]]


@probe
def on_disk():
    # What was submitted is read back from disk. That the current graph must fit in memory
    # is documented, not shown.
    with turingdb() as name:
        run(*write("CREATE (:Kept {x: 42})"), on=name)
        restart(name)
        assert run("MATCH (k:Kept) RETURN k.x", on=name) == [[[42]]]


@probe
def in_memory():
    with turingdb("-in-memory") as name:
        query = "MATCH (n:N) RETURN count(n)"
        assert run(*write("CREATE (:N)"), query, on=name)[-1] == [[1]]
        restart(name)
        assert run(query, on=name) == [[[0]]]


@probe
def embedded():
    # The engine is a library inside this Python process, with no server.
    script = (
        "from turingdb import EmbeddedClient\n"
        "c = EmbeddedClient('/tmp/embedded')\n"
        "c.new_change(); c.query('CREATE (:N {x: 42})'); c.query('CHANGE SUBMIT'); c.checkout()\n"
        "print(c.query('MATCH (n:N) RETURN n.x').values.tolist())\n"
    )
    run_alone = ["docker", "run", "--rm", *MEMORY, "--entrypoint", "python3", IMAGE]
    done = subprocess.run([*run_alone, "-c", script], capture_output=True, text=True)
    assert done.returncode == 0 and "[[42]]" in done.stdout, done.stderr or done.stdout


@probe
def server():
    assert run("RETURN 40 + 2", port=6666) == [[[42]]]


@probe
def container_image():
    assert (
        VERSION
        == inside(
            server_id,
            "python3",
            "-c",
            "import importlib.metadata as m; print(m.version('turingdb'))",
        ).strip()
    )


@probe
def authentication():
    token = "TURINGDB_AUTH_TOKEN=probe-token"
    with turingdb("-auth-on", "-e", token) as name:
        assert run("RETURN 1", on=name, token="probe-token") == [[[1]]]
        refused(lambda: run("RETURN 1", on=name, token="other"), "unauthorized")
        # A request without any token.
        address = f"http://127.0.0.1:{published(name, 6666)}/query"
        refused(lambda: urllib.request.urlopen(address, envelope(b"RETURN 1"), 20), "401")


@probe
def bulk_import():
    lines = [
        {"type": "node", "id": "0", "labels": ["P"], "properties": {"name": "Ada"}},
        {"type": "node", "id": "1", "labels": ["P"], "properties": {"name": "Bo"}},
        {"type": "relationship", "id": "0", "label": "KNOWS", "start": {"id": "0"},
         "end": {"id": "1"}, "properties": {}},
    ]  # fmt: skip
    text = "".join(json.dumps(line) + "\n" for line in lines)
    inside(server_id, "tee", f"{DATA}/people.jsonl", text=text)
    query = "MATCH (a:P)-[:KNOWS]->(b:P) RETURN a.name, b.name"
    steps = ("LOAD JSONL 'people.jsonl' AS people", ["set_graph", "people"], query)
    assert run(*steps)[-1] == [["Ada", "Bo"]]


def envelope(query: bytes) -> bytes:
    """A query goes in a small binary frame: length, text, length of the parameters."""
    return struct.pack("<I", len(query)) + query + struct.pack("<I", 0)


@probe
def http_api():
    address = f"http://127.0.0.1:{ports[6666]}/query"
    body = envelope(b"RETURN 'over ' + 'http' AS answer")
    reply = urllib.request.urlopen(address, body, 20)
    assert reply.headers["Content-type"] == "application/turing-proto"
    text = reply.read()
    assert b"answer" in text and b"over http" in text, text


@probe
def bolt():
    with socket.create_connection(("127.0.0.1", ports[6666]), timeout=5) as client:
        client.sendall(bytes.fromhex("6060b017") + bytes(3) + b"\x04" + bytes(12))
        try:
            answer = client.recv(4)
        except (ConnectionError, TimeoutError):
            answer = b""
    # A Bolt server answers with the version it chose, 4 here.
    assert answer != b"\x00\x00\x00\x04", answer


@probe
def command_line():
    run_alone = ["docker", "run", "--rm", "-i", *MEMORY, "--entrypoint", "turingdb", IMAGE]
    query = "RETURN 40 + 2 AS answer\nquit\n"
    done = subprocess.run([*run_alone, "start"], input=query, capture_output=True, text=True)
    assert "| answer |" in done.stdout and "| 42 " in done.stdout, done.stdout[-2000:]


@probe
def visual_interface():
    address = f"http://127.0.0.1:{ports[8080]}/"
    wait_until(lambda: b"<title>" in urllib.request.urlopen(address, timeout=10).read())
    page = urllib.request.urlopen(address, timeout=10).read()
    assert b"turing" in page.lower(), page[:500]


if __name__ == "__main__":
    with turingdb() as server_id:
        ports = {port: published(server_id, port) for port in (6666, 8080)}
        main("TuringDB", VERSION)
