# /// script
# requires-python = ">=3.12"
# dependencies = ["pyoxigraph==0.5.14"]
# ///
"""Confirms Oxigraph features by running them. Needs Linux (the server is the released
binary) and gcc, and Docker for the container image: uv run probes/probe_oxigraph.py"""

import io
import json
import os
import platform
import socket
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.parse
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pyoxigraph
from common import container, download, free_port, main, probe, refused, wait_until
from pyoxigraph import Literal, NamedNode, RdfFormat, Store

VERSION = "0.5.14"
RELEASE = f"https://github.com/oxigraph/oxigraph/releases/download/v{VERSION}"
BINARIES = {
    "x86_64": "0798be325c7dde0faa58392435653736b67bf4c7b897d39267feb20e4d740ae2",
    "aarch64": "6c5c5b2472a74b658d91360624503f7f0b4cee477c37f74af0d173d1f0745c55",
}
IMAGE = (
    f"ghcr.io/oxigraph/oxigraph:{VERSION}"
    "@sha256:85b1102114e7d6d234fe893adad291c6dfa2fb0967fe95c4761bf9d54b430f19"
)
NPM = f"https://registry.npmjs.org/oxigraph/-/oxigraph-{VERSION}.tgz"
NPM_SHA256 = "48595f45bc815e23474e499f6d3f64d26a2d4642e19dc14ae3fb81ec42ee1b41"
EX = "PREFIX : <http://example.com/> "
folder: Path
binary: str
BASE: str


def new_path() -> str:
    return str(Path(tempfile.mkdtemp(dir=folder)) / "db")


def graph(update: str = "", path: str | None = None) -> Store:
    """A new store after running the update."""
    store = Store(path) if path else Store()
    if update:
        store.update(EX + update)
    return store


def rows(store: Store, query: str) -> list[list]:
    found = store.query(EX + query)
    names = found.variables
    return [[row[name] and row[name].value for name in names] for row in found]


def count(store: Store) -> int:
    return int(rows(store, "SELECT (COUNT(*) AS ?n) WHERE { ?s ?p ?o }")[0][0])


def run(*arguments: str, stdin: str = "") -> subprocess.CompletedProcess:
    command = [binary, *arguments]
    return subprocess.run(command, input=stdin, capture_output=True, text=True, check=True)


def elsewhere(code: str, path: str, **environment: str) -> str:
    """Runs Python in another process, with `db` open on `path`."""
    start = f"import os\nfrom pyoxigraph import *\ndb = Store({path!r})\n"
    done = subprocess.run(
        [sys.executable, "-c", start + code],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **environment},
    )
    return done.stdout


@contextmanager
def serving(*arguments: str) -> Iterator[str]:
    """The released server, or `serve-read-only` if asked. Gives its address."""
    port = free_port()
    command = arguments or ("serve", "--location", new_path())
    process = subprocess.Popen(
        [binary, *command, "--bind", f"127.0.0.1:{port}"], stderr=subprocess.DEVNULL
    )
    try:
        url = f"http://127.0.0.1:{port}"
        wait_until(lambda: urllib.request.urlopen(url, timeout=5).status == 200)
        yield url
    finally:
        process.kill()
        process.wait()


def call(url: str, body: str | None = None, content: str = "", method: str | None = None):
    headers = {"Content-Type": content} if content else {}
    data = None if body is None else body.encode()
    request = urllib.request.Request(url, data, headers, method=method)
    return urllib.request.urlopen(request, timeout=20)


def update(base: str, text: str, **headers: str):
    headers = {"Content-Type": "application/sparql-update", **headers}
    request = urllib.request.Request(f"{base}/update", (EX + text).encode(), headers)
    return urllib.request.urlopen(request, timeout=20)


def select(base: str, text: str) -> list[list]:
    url = f"{base}/query?" + urllib.parse.urlencode({"query": EX + text})
    request = urllib.request.Request(url, headers={"Accept": "application/sparql-results+json"})
    found = json.load(urllib.request.urlopen(request, timeout=20))
    names = found["head"]["vars"]
    return [[row[n]["value"] for n in names] for row in found["results"]["bindings"]]


@probe
def property_graph():
    g = graph()
    g.update(EX + 'INSERT DATA { :a a :Person; :name "Ann"; :knows :b }')
    assert rows(g, "SELECT ?n WHERE { ?p a :Person; :name ?n; :knows :b }") == [["Ann"]]
    # A relationship has no properties of its own. A second identical one is the same triple.
    g.update(EX + "INSERT DATA { :a :knows :b }")
    assert rows(g, "SELECT ?o WHERE { :a :knows ?o }") == [["http://example.com/b"]]
    # RDF 1.2 can say something about a triple, through a separate reifying node.
    g.update(
        EX + "INSERT DATA { _:r <http://www.w3.org/1999/02/22-rdf-syntax-ns#reifies> "
        "<<( :a :knows :b )>>; :since 2020 }"
    )
    found = rows(
        g,
        "SELECT ?y WHERE { ?r <http://www.w3.org/1999/02/22-rdf-syntax-ns#reifies> "
        "<<( :a :knows :b )>>; :since ?y }",
    )
    assert found == [["2020"]]


@probe
def rdf():
    g = Store()
    turtle = "@prefix : <http://example.com/> . :a :p :b ."
    g.load(turtle, RdfFormat.TURTLE)
    assert rows(g, "SELECT ?s WHERE { ?s :p :b }") == [["http://example.com/a"]]


@probe
def nested_values():
    g = graph()
    for value in ([1, 2], {"x": 1}):
        refused(lambda v=value: Literal(v), "must be a str, an int, a float or a bool")
    # A list in Turtle or SPARQL becomes a chain of triples, not one value.
    g.update(EX + "INSERT DATA { :a :list (1 2) }")
    assert count(g) == 5


@probe
def temporal_spatial():
    g = Store()
    later = 'ASK { FILTER("2026-12-31"^^<http://www.w3.org/2001/XMLSchema#date> > '
    later += '"2026-01-01"^^<http://www.w3.org/2001/XMLSchema#date>) }'
    assert bool(g.query(later))
    inside = (
        "PREFIX geo: <http://www.opengis.net/ont/geosparql#> "
        "PREFIX geof: <http://www.opengis.net/def/function/geosparql/> "
        'ASK { FILTER(geof:sfWithin("POINT(1 1)"^^geo:wktLiteral, '
        '"POLYGON((0 0, 0 2, 2 2, 2 0, 0 0))"^^geo:wktLiteral)) }'
    )
    assert bool(g.query(inside))


@probe
def other_languages():
    g = graph("INSERT DATA { :a :p :b }")
    assert count(g) == 1
    refused(lambda: g.query("MATCH (n) RETURN n"), "SyntaxError")
    refused(lambda: g.query("{ __typename }"), "SyntaxError")


@probe
def variable_length_paths():
    g = graph("INSERT DATA { :n1 :r :n2 . :n2 :r :n3 . :n3 :r :n4 }")
    found = rows(g, "SELECT ?n WHERE { :n1 :r+ ?n } ORDER BY ?n")
    assert [n[-2:] for [n] in found] == ["n2", "n3", "n4"]
    refused(lambda: g.query(EX + "SELECT ?n WHERE { :n1 :r{1,2} ?n }"), "SyntaxError")


@probe
def user_functions():
    name = NamedNode("http://example.com/double")
    functions = {name: lambda term: Literal(int(term.value) * 2)}
    found = Store().query(EX + "SELECT (:double(21) AS ?n) WHERE {}", custom_functions=functions)
    assert [row["n"].value for row in found] == ["42"]
    with serving() as base:
        # The server has no way to add one: it does not know the function.
        refused(lambda: select(base, "SELECT (:double(21) AS ?n) WHERE {}"), "500")


@probe
def property_indexes():
    g = graph("INSERT DATA { :a :v 1 . :b :v 50 }")
    for statement in ("CREATE INDEX ON :v", "CREATE INDEX FOR (n) ON (n.v)"):
        refused(lambda s=statement: g.update(EX + s), "SyntaxError")
    # A range is a filter over everything the predicate matches.
    plan = run_explain("SELECT ?s WHERE { ?s <http://example.com/v> ?v FILTER(?v > 48) }")
    assert "Filter" in plan and "QuadPattern" in plan, plan


def run_explain(query: str) -> str:
    path = new_path()
    graph("INSERT DATA { :a :v 1 . :b :v 50 }", path).flush()
    done = run(
        "query", "--location", path, "--query", query, "--results-format", "csv", "--explain"
    )
    return done.stderr


@probe
def query_plans():
    assert "QuadPattern" in run_explain("SELECT ?s WHERE { ?s ?p ?o }")


# Counts the calls that force data to disk.
COUNT_SYNCS = r"""
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <stdlib.h>
#include <unistd.h>
static void note(void) {
    int log = open(getenv("SYNC_LOG"), O_WRONLY | O_CREAT | O_APPEND, 0600);
    if (write(log, "x", 1) != 1) abort();
    close(log);
}
#define COUNTED(name) \
    int name(int fd) { \
        note(); \
        return ((int (*)(int))dlsym(RTLD_NEXT, #name))(fd); \
    }
COUNTED(fsync)
COUNTED(fdatasync)
"""


def syncs() -> tuple[int, int]:
    """How often 100 commits force data to disk, and how often a flush() after them does."""
    source = folder / "syncs.c"
    source.write_text(COUNT_SYNCS)
    library, log = str(folder / "syncs.so"), Path(new_path()).parent / "log"
    subprocess.run(["gcc", "-shared", "-fPIC", "-o", library, str(source), "-ldl"], check=True)
    code = """
def syncs():
    return os.path.getsize(os.environ["SYNC_LOG"])
start = syncs()
for i in range(100):
    db.add(Quad(NamedNode(f"http://example.com/{i}"), NamedNode("http://example.com/p"),
                Literal(i)))
committed = syncs()
db.flush()
print(committed - start, syncs() - committed)
"""
    out = elsewhere(code, new_path(), LD_PRELOAD=library, SYNC_LOG=str(log))
    commits, flush = out.split()
    return int(commits), int(flush)


@probe
def acid():
    g = graph(path=new_path())
    # The second operation fails, so the first is undone.
    failing = "INSERT DATA { :a :p 1 } ; DROP GRAPH :missing"
    refused(lambda: g.update(EX + failing), "does not exist")
    assert count(g) == 0
    path = new_path()
    # Committed, then the process ends without closing anything.
    elsewhere("db.update('INSERT DATA { <a:a> <a:p> 1, 2 }'); os._exit(0)", path)
    assert count(Store(path)) == 2
    # Yet no commit waits for the disk, so a power loss could take it.
    commits, _ = syncs()
    assert commits == 0, commits


@probe
def durability_settings():
    commits, flush = syncs()
    assert commits == 0 and flush > 0, (commits, flush)
    # Neither the library nor the server takes a setting.
    refused(lambda: Store(new_path(), sync=True), "unexpected keyword")
    assert "sync" not in run("serve", "--help").stdout.lower()


@probe
def isolation_level():
    g = graph("INSERT DATA { :a :p 1 . :b :p 2 }", new_path())
    reading = iter(g.query("SELECT ?s WHERE { ?s ?p ?o }"))
    next(reading)
    g.update(EX + "INSERT DATA { :c :p 3 . :d :p 4 }")
    # The running query does not see the commit. A new one does.
    assert len(list(reading)) == 1
    assert count(g) == 4


def two_writers(store: Store) -> list[list]:
    """Two updates add one to a counter, the second while the first is still open."""
    wait = NamedNode("http://example.com/wait")
    entered, go = threading.Event(), threading.Event()

    def pause(term):
        entered.set()
        assert go.wait(20)
        return term

    step = "DELETE { :c :v ?old } INSERT { :c :v ?new } WHERE { :c :v ?old "
    step += "BIND(?old + 1 AS ?new) "
    first = threading.Thread(
        target=store.update,
        args=(EX + step + "BIND(:wait(?old) AS ?held) }",),
        kwargs={"custom_functions": {wait: pause}},
    )
    first.start()
    try:
        assert entered.wait(20)
        store.update(EX + step + "}")
        assert first.is_alive() and rows(store, "SELECT ?v WHERE { :c :v ?v }") == [["1"]]
    finally:
        go.set()
        first.join()
    return rows(store, "SELECT ?v WHERE { :c :v ?v }")


@probe
def concurrent_writers():
    g = graph("INSERT DATA { :c :v 0 }", new_path())
    # Both commit, and one increment is lost: the conflict is not detected.
    assert two_writers(g) == [["1"]]


@probe
def full_text_index():
    g = graph('INSERT DATA { :a :t "graph databases" . :b :t "one graph" . :c :t "cooking" }')
    found = rows(g, 'SELECT ?s WHERE { ?s :t ?t FILTER(CONTAINS(?t, "graph")) } ORDER BY ?s')
    assert [s[-1] for [s] in found] == ["a", "b"]


@probe
def on_disk():
    path = new_path()
    elsewhere("db.update('INSERT DATA { <a:a> <a:p> \"kept\" }')", path)
    assert rows(Store(path), "SELECT ?o WHERE { ?s ?p ?o }") == [["kept"]]


@probe
def in_memory():
    before = set(os.listdir())
    assert count(graph("INSERT DATA { :a :p 1 }")) == 1
    assert set(os.listdir()) == before
    with serving("serve") as base:
        update(base, "INSERT DATA { :a :p 1 }")
        assert select(base, "SELECT ?o WHERE { ?s ?p ?o }") == [["1"]]


@probe
def embedded():
    # The database is a library inside this Python process.
    assert pyoxigraph.__version__ == VERSION
    assert count(graph("INSERT DATA { :a :p 1 }")) == 1


@probe
def server():
    with serving() as base:
        assert call(base).headers["Server"] == f"Oxigraph/{VERSION}"


@probe
def linux():
    assert platform.system() == "Linux"
    assert VERSION in run("--version").stdout


@probe
def container_image():
    with container(IMAGE, 7878) as (_, port):
        url = f"http://127.0.0.1:{port}"
        wait_until(lambda: call(url).headers["Server"] == f"Oxigraph/{VERSION}", 120)


@probe
def webassembly():
    with tarfile.open(download(NPM, NPM_SHA256)) as package:
        modules = [m for m in package.getmembers() if m.name.endswith(".wasm")]
        assert modules
        for module in modules:
            assert package.extractfile(module).read(4) == b"\0asm"


@probe
def online_backup():
    g = graph("INSERT DATA { :seed :p 0 }", new_path())
    stop, written = threading.Event(), [0]

    def write():
        while not stop.is_set():
            g.update(EX + f"INSERT DATA {{ :w{written[0]} :p 1 }}")
            written[0] += 1

    writer = threading.Thread(target=write)
    writer.start()
    try:
        wait_until(lambda: written[0] > 20)
        target = new_path()
        before = written[0]
        g.backup(target)
        after = written[0]
        wait_until(lambda: written[0] > after)
    finally:
        stop.set()
        writer.join()
    assert before + 1 <= count(Store(target)) <= after + 2
    with serving() as base:
        refused(lambda: call(f"{base}/backup", "", method="POST"), "404")


@probe
def branching():
    path, target = new_path(), new_path()
    g = graph("INSERT DATA { :a :p 1 }", path)
    g.flush()
    g.backup(target)
    linked = [f for f in Path(target).glob("*.sst") if f.stat().st_nlink > 1]
    assert linked, "no file is shared"
    branch = Store(target)
    branch.update(EX + "INSERT DATA { :branch :p 2 }")
    g.update(EX + "INSERT DATA { :main :p 3 }")
    query = "SELECT ?o WHERE { ?s ?p ?o } ORDER BY ?o"
    assert rows(branch, query) == [["1"], ["2"]]
    assert rows(g, query) == [["1"], ["3"]]


@probe
def bulk_import():
    path, source = new_path(), folder / "many.nt"
    lines = (f"<a:{i}> <a:p> <a:o> .\n" for i in range(10_000))
    source.write_text("".join(lines))
    run("load", "--location", path, "--file", str(source))
    assert count(Store.read_only(path)) == 10_000
    table = folder / "people.csv"
    table.write_text("name\nAnn\n")
    refused(
        lambda: run("load", "--location", new_path(), "--file", str(table)), "CalledProcessError"
    )


@probe
def export():
    path = new_path()
    original = graph('INSERT DATA { :a :p "Malmö" . GRAPH :g { :b :p :c } }', path)
    original.flush()
    target = folder / "exported.nq"
    run("dump", "--location", path, "--file", str(target))
    copy = Store()
    copy.load(path=target)
    assert set(copy) == set(original) and len(copy) == 2
    out = io.BytesIO()
    original.dump(out, RdfFormat.TRIG)
    assert "Malmö" in out.getvalue().decode()


@probe
def command_line():
    path = new_path()
    run("load", "--location", path, "--format", "nt", stdin="<a:a> <a:p> <a:o> .\n")
    query = "SELECT ?o WHERE { ?s ?p ?o }"
    done = run("query", "--location", path, "--query", query, "--results-format", "csv")
    assert done.stdout.split() == ["o", "a:o"]


@probe
def http_api():
    with serving() as base:
        assert update(base, "INSERT DATA { :a :p 7 }").status == 204
        assert select(base, "SELECT ?o WHERE { ?s ?p ?o }") == [["7"]]


@probe
def distributed_queries():
    with serving() as far, serving() as near:
        update(far, "INSERT DATA { :a :city :haifa }")
        update(near, 'INSERT DATA { :a :name "Ann" }')
        found = select(
            near,
            f"SELECT ?n ?c WHERE {{ ?p :name ?n SERVICE <{far}/query> {{ ?p :city ?c }} }}",
        )
        assert found == [["Ann", "http://example.com/haifa"]]


@probe
def visual_interface():
    with serving() as base:
        assert b"new Yasgui" in call(base).read()
        assert len(call(f"{base}/yasgui.min.js").read()) > 10_000


@probe
def authentication():
    # A stranger writes, with no credentials or with made-up ones.
    with serving() as base:
        for headers in ({}, {"Authorization": "Bearer made-up"}):
            assert update(base, "INSERT DATA { :a :p 1 }", **headers).status == 204


@probe
def role_based_access():
    # Every client may also delete everything. There are no users to limit.
    with serving() as base:
        update(base, "INSERT DATA { :a :p 1 }")
        assert call(f"{base}/store", method="DELETE").status == 204
        assert select(base, "SELECT ?o WHERE { ?s ?p ?o }") == []
        refused(lambda: update(base, "CREATE USER reader"), "400")


@probe
def encryption_in_transit():
    with serving() as base:
        address = ("127.0.0.1", int(base.rsplit(":", 1)[1]))

        def handshake():
            context = ssl._create_unverified_context()
            with socket.create_connection(address, timeout=5) as plain:
                context.wrap_socket(plain).close()

        refused(handshake, "SSL", "timed out", "ConnectionReset")
        options = run("serve", "--help").stdout.lower()
        assert not any(word in options for word in ("tls", "cert", "https"))


@probe
def bolt():
    with serving() as base:
        with socket.create_connection(("127.0.0.1", int(base.rsplit(":", 1)[1])), 10) as client:
            # The Bolt handshake: a magic number and four versions the client speaks.
            client.sendall(bytes.fromhex("6060b01700000405" + "00000000" * 3))
            client.shutdown(socket.SHUT_WR)
            reply = client.recv(100)
        # A Bolt server answers with four bytes, the version it chose.
        assert not reply or reply.startswith(b"HTTP/"), reply


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary)
        arch = {"arm64": "aarch64", "amd64": "x86_64"}.get(platform.machine().lower())
        arch = arch or platform.machine()
        if sys.argv[1:] != ["container_image"]:
            url = f"{RELEASE}/oxigraph_v{VERSION}_{arch}_linux_gnu"
            binary = str(download(url, BINARIES[arch]))
        main("Oxigraph", VERSION)
