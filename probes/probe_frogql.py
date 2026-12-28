# /// script
# requires-python = ">=3.12"
# dependencies = ["frogql==0.6.0"]
# ///
"""Confirms froGQL features by running them. Downloads the frogql command,
so it needs Linux: uv run probes/probe_frogql.py"""

import importlib.metadata
import itertools
import json
import platform
import socket
import subprocess
import tarfile
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

import frogql
from common import download, free_port, main, probe, refused, wait_until

VERSION = "0.6.0"
RELEASES = {
    "x86_64": "eda8c80d36619e1dd59946d2b43e6f1c054d4b4e3c796c3778d397fbe6da53d6",
    "aarch64": "06d1dc6dab7bc6db4ec286fef7e151a287c88db22646f4ca271812d14200cde5",
}
names = (f"probe{i}.gdb" for i in itertools.count())
folder: Path
FROGQL: Path


def install() -> Path:
    machine = platform.machine()
    name = f"frogql-{machine}-unknown-linux-gnu"
    url = f"https://github.com/pleiad/frogql/releases/download/v{VERSION}/{name}.tar.xz"
    with tarfile.open(download(url, RELEASES[machine])) as archive:
        archive.extractall(folder, filter="data")
    return folder / name / "frogql"


def graph(*setup: str):
    """A new database after running the setup statements."""
    new = frogql.open(str(folder / next(names)))
    for query in setup:
        new.execute(query)
    return new


def rows(on, query: str) -> list[list]:
    return [list(row.values()) for row in on.execute(query)]


def command(*arguments: object, script: str = "") -> str:
    done = subprocess.run(
        [FROGQL, *map(str, arguments)], input=script, capture_output=True, text=True, cwd=folder
    )
    assert done.returncode == 0, done.stderr or done.stdout
    return done.stdout


CHAIN = (
    *(f"INSERT (:N {{id: {i}}})" for i in range(1, 6)),
    *(
        f"MATCH (a:N), (b:N) WHERE a.id = {i} AND b.id = {i + 1} INSERT (a)-[:R]->(b)"
        for i in range(1, 5)
    ),
)


@probe
def property_graph():
    g = graph("INSERT (:A {x: 1})-[:R {y: 2}]->(:B)")
    assert rows(g, "MATCH (a:A)-[r:R]->(:B) RETURN a.x, r.y") == [[1, 2]]


@probe
def typed_schema():
    g = graph("CREATE GRAPH TYPE t AS { (:City {name STRING}) }", "USE GRAPH TYPE t")
    g.execute("INSERT (:City {name: 'Malmö'})")
    refused(lambda: g.execute("INSERT (:City {name: 5})"), "graph type violation")


@probe
def nested_values():
    g = graph("INSERT (:A {list: [1, [2, 3]], map: {x: [4]}})")
    assert rows(g, "MATCH (a:A) RETURN a.list, a.map") == [[[1, [2, 3]], {"x": [4]}]]


@probe
def temporal_spatial():
    g = graph("INSERT (:A {x: 1})")
    query = "MATCH (a:A) WHERE DATE('2026-12-27') < DATE('2027-01-01') RETURN DATE('2026-12-27')"
    assert rows(g, query) == [["2026-12-27"]]
    # A date cannot be saved, and there is no point function.
    g.execute("MATCH (a:A) SET a.d = DATE('2026-12-27')")
    refused(g.save, "temporal values cannot be stored")
    refused(lambda: g.execute("MATCH (a:A) RETURN point(1, 2)"), "unexpected token lparen")


@probe
def opencypher():
    g = graph("INSERT (:N {id: 1})")
    refused(lambda: g.execute("CREATE (:N)"), "after create, expected graph or index")
    refused(lambda: g.execute("MATCH (n:N) WITH n RETURN n"), '"with"')
    refused(lambda: g.execute("MATCH (a)-[:R*1..2]->(b) RETURN b"), "got star")


@probe
def gql():
    # INSERT, quantified paths and path selectors come from GQL.
    g = graph("INSERT (:N {id: 1})-[:R]->(:N {id: 2})")
    query = "MATCH (a:N {id: 1}) MATCH ANY SHORTEST (a)-[:R]->{1,3}(b) RETURN b.id"
    assert rows(g, query) == [[2]]
    # GQL's NEXT, which chains query parts, is missing.
    refused(lambda: g.execute("MATCH (a:N) NEXT MATCH (b:N) RETURN b"), '"next"')


@probe
def variable_length_paths():
    query = "MATCH (a:N)-[:R]->{1,3}(b) WHERE a.id = 1 RETURN b.id ORDER BY b.id"
    assert rows(graph(*CHAIN), query) == [[2], [3], [4]]


@probe
def shortest_paths():
    start = "MATCH (a:N {id: 1}), (b:N {id: 5}) "
    query = start + "MATCH p = ANY SHORTEST (a)-[:R]->*(b) RETURN PATH_LENGTH(p)"
    assert rows(graph(*CHAIN), query) == [[4]]
    # With weights, the direct road still wins although the detour is cheaper.
    roads = graph(
        "INSERT (:N {id: 1})",
        "INSERT (:N {id: 2})",
        "MATCH (a:N {id: 1}), (b:N {id: 2}) INSERT (a)-[:R {km: 10}]->(b)",
        "MATCH (a:N {id: 1}), (b:N {id: 2}) INSERT (a)-[:R {km: 1}]->(:N {id: 3})",
        "MATCH (a:N {id: 3}), (b:N {id: 2}) INSERT (a)-[:R {km: 1}]->(b)",
    )
    query = (
        "MATCH (a:N {id: 1}), (b:N {id: 2})"
        " MATCH p = ANY SHORTEST (a)-[:R]->*(b) RETURN PATH_LENGTH(p)"
    )
    assert rows(roads, query) == [[1]]
    cheapest = "MATCH p = ANY CHEAPEST (a:N)-[:R COST km]->*(b:N) RETURN p"
    refused(lambda: roads.execute(cheapest), "cheapest")


@probe
def user_functions():
    g = graph("INSERT (:N {x: 1})")
    create = "CREATE FUNCTION twice(x) RETURN x * 2"
    refused(lambda: g.execute(create), "after create, expected graph or index")
    refused(lambda: g.execute("MATCH (n:N) RETURN twice(n.x)"), "unexpected token lparen")


@probe
def graph_algorithms():
    g = graph("INSERT (:N)-[:R]->(:N)")
    refused(lambda: g.execute("CALL pagerank()"), 'got name("call")')
    refused(lambda: g.execute("MATCH (n:N) RETURN pagerank(n)"), "unexpected token lparen")


@probe
def full_text_index():
    g = graph("INSERT (:D {t: 'graph databases'})")
    refused(lambda: g.execute("MATCH (d:D) WHERE d.t CONTAINS 'graph' RETURN d"), '"contains"')
    create = "CREATE FULLTEXT INDEX words ON :D(t)"
    refused(lambda: g.execute(create), "after create, expected graph or index")


@probe
def property_indexes():
    # Two nodes share each value, so no index appears by itself.
    g = graph(*(f"INSERT (:N {{id: {i // 2}}})" for i in range(20)))
    assert rows(g, "SHOW INDEXES") == []
    g.execute("CREATE BTREE INDEX ids ON :N(id)")
    listed = g.execute("SHOW INDEXES")
    assert [(i["name"], i["kind"], i["auto"]) for i in listed] == [("ids", "BTREE", False)]
    query = "MATCH (n:N) WHERE n.id > 8 RETURN n.id ORDER BY n.id"
    assert rows(g, query) == [[9], [9]]


@probe
def acid():
    store = str(folder / "acid.gdb")
    connection = frogql.open(store)
    connection.execute("CREATE GRAPH TYPE t AS { (:T {v INT}) }")
    connection.execute("USE GRAPH TYPE t")
    connection.save()
    connection.execute("INSERT (:T {v: 1})")
    # One failing statement undoes every change since the last save.
    refused(lambda: connection.execute("INSERT (:T {v: 'x'})"), "every unsaved change was undone")
    assert connection.node_count == 0
    # A change that was not saved is gone after reopening. A saved one stays.
    connection.execute("INSERT (:T {v: 2})")
    connection = frogql.open(store)
    assert connection.node_count == 0
    connection.execute("INSERT (:T {v: 3})")
    connection.save()
    assert rows(frogql.open(store), "MATCH (t:T) RETURN t.v") == [[3]]


@probe
def concurrent_writers():
    store = str(folder / "writers.gdb")
    frogql.open(store).save()
    first, second = frogql.open(store), frogql.open(store)
    first.execute("INSERT (:W {id: 1})")
    second.execute("INSERT (:W {id: 2})")
    first.save()
    second.save()
    # The second save replaces the file, and the first writer's node is lost.
    assert rows(frogql.open(store), "MATCH (w:W) RETURN w.id") == [[2]]


@probe
def on_disk():
    # A new process reads what another one saved.
    command("disk.gdb", script="INSERT (:N {name: 'kept'})\n.save\n.quit\n")
    assert rows(frogql.open(str(folder / "disk.gdb")), "MATCH (n:N) RETURN n.name") == [["kept"]]


@probe
def embedded():
    # The engine is a library inside this Python process.
    assert importlib.metadata.version("frogql") == VERSION
    assert graph("INSERT (:N)").node_count == 1


@probe
def server():
    # The only network mode hands out the browser explorer. It takes no queries.
    command("served.gdb", script="INSERT (:N)\n.save\n.quit\n")
    port = free_port()
    process = subprocess.Popen(
        [FROGQL, "--serve", folder / "served.gdb", "--port", str(port)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    try:
        wait_until(lambda: socket.create_connection(("127.0.0.1", port), 1).close() or True)
        base = f"http://127.0.0.1:{port}"
        assert b"froGQL explorer" in urllib.request.urlopen(base, timeout=10).read()
        request = urllib.request.Request(f"{base}/query", b"MATCH (n) RETURN n")
        refused(lambda: urllib.request.urlopen(request, timeout=10), "404")
    finally:
        process.terminate()
        process.wait()


@probe
def http_api():
    server()


@probe
def export():
    script = (
        "INSERT (:City {name: 'Malmö'})-[:PART_OF {since: 1}]->(:Country)\n"
        ".dump-json out.json\n.quit\n"
    )
    command("source.gdb", script=script)
    dumped = json.loads((folder / "out.json").read_text())
    assert len(dumped["nodes"]) == 2 and dumped["edges"][0]["props"] == {"since": 1}
    command("copy.gdb", "--import-json", "out.json", script=".quit\n")
    query = "MATCH (a:City)-[r:PART_OF]->(:Country) RETURN a.name, r.since"
    assert rows(frogql.open(str(folder / "copy.gdb")), query) == [["Malmö", 1]]


@probe
def bulk_import():
    source = folder / "csv"
    source.mkdir()
    (source / "Person.csv").write_text("vid,name\n1,Ada\n2,Bo\n")
    (source / "Knows.csv").write_text("SRC_ID,DST_ID\n1,2\n")
    files = [
        {"path": "Person.csv", "columns": {"vid": "INT64", "name": "STRING"}},
        {"path": "Knows.csv", "label": "Knows", "columns": {"SRC_ID": "INT64", "DST_ID": "INT64"}},
    ]
    (source / "spanner_import_config.json").write_text(json.dumps({"files": files}))
    command("imported.gdb", "--import-csv", source, script=".quit\n")
    query = "MATCH (a:Person)-[:Knows]->(b:Person) RETURN a.name, b.name"
    assert rows(frogql.open(str(folder / "imported.gdb")), query) == [["Ada", "Bo"]]


@probe
def command_line():
    assert command("--version").strip() == f"frogql {VERSION}"
    out = command("cli.gdb", script="INSERT (:N {n: 'hello'})\nMATCH (x:N) RETURN x.n\n.quit\n")
    assert '"hello"' in out


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary)
        FROGQL = install()
        main("froGQL", VERSION)
