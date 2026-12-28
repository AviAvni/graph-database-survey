# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Confirms TypeDB features by running them. Needs Docker: uv run probes/probe_typedb.py
Queries go over the HTTP API. TypeDB Console is downloaded and runs inside the server container."""

import itertools
import json
import platform
import ssl
import subprocess
import tarfile
import tempfile
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager

from common import PLAIN_TEXT, container, download, main, probe, refused, wait_until

VERSION = "3.15.0"
IMAGE = (
    f"typedb/typedb:{VERSION}"
    "@sha256:c6fd4a9bccad92cad65fc15cbc2e117319c980dc34dadaaf0805c6babe15fe2d"
)
OPTIONS = (
    "--diagnostics.reporting.metrics=false",
    "--diagnostics.reporting.errors=false",
    "--storage.rocksdb.cache-size=256mb",
)
ARCH = "arm64" if platform.machine() in ("arm64", "aarch64") else "x86_64"
CONSOLE_SHA256 = {
    "x86_64": "7504d576fadb091887b29a56ebd0f12bba86094f548b28059eb7e062bf7cac0b",
    "arm64": "154f3cc62c529e309804e09142349f7344f0c56215f52133a8f8c10839d5dd09",
}
names = (f"probe{i}" for i in itertools.count())
box: str  # the id of the main container
port: int


class Client:
    """A signed-in user of one server."""

    def __init__(self, at: int, user="admin", password="password", scheme="http"):
        self.base, self.token = f"{scheme}://127.0.0.1:{at}", ""
        login = {"username": user, "password": password}
        self.token = self.call("POST", "/v1/signin", login)["token"]

    def call(self, method: str, path: str, body: dict | None = None):
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.base + path, data, headers, method=method)
        context = ssl._create_unverified_context()
        try:
            text = urllib.request.urlopen(request, timeout=30, context=context).read().decode()
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"{error.code}: {error.read().decode()}") from None
        return json.loads(text) if text else None


db: Client


def rows(answer: dict) -> list:
    """Documents as they are, and rows as {variable: value or type label}."""
    if answer["answerType"] == "conceptDocuments":
        return answer["answers"]
    return [
        {name: one.get("value", one.get("type", {}).get("label")) for name, one in row.items()}
        for row in (found["data"] for found in answer["answers"] or [])
    ]


class Database:
    def __init__(self, client: Client | None = None, name: str | None = None):
        self.client = client or db
        self.name = name or next(names)

    def run(self, kind: str, query: str) -> list:
        body = {"databaseName": self.name, "transactionType": kind, "query": query, "commit": True}
        return rows(self.client.call("POST", "/v1/query", body))

    def read(self, query: str) -> list:
        return self.run("read", query)

    def write(self, query: str) -> list:
        return self.run("write", query)

    def define(self, query: str) -> list:
        return self.run("schema", query)

    def count(self, pattern: str) -> int:
        return self.read(f"match {pattern}; reduce $count = count;")[0]["count"]

    def open(self, kind: str = "write") -> str:
        body = {"databaseName": self.name, "transactionType": kind}
        return self.client.call("POST", "/v1/transactions/open", body)["transactionId"]

    def step(self, transaction: str, action: str, query: str | None = None) -> list | None:
        body = None if query is None else {"query": query}
        path = f"/v1/transactions/{transaction}/{action}"
        answer = self.client.call("POST", path, body)
        return rows(answer) if action == "query" else None


SCHEMA = """define
attribute name value string; attribute age value integer; attribute since value integer;
entity person, owns name @key, owns age @range(0..150), plays knows:source, plays knows:target;
relation knows, relates source, relates target, owns since;
"""


def graph(*writes: str, client: Client | None = None) -> Database:
    """A new database with the schema above, after running the writes."""
    new = Database(client)
    new.client.call("POST", f"/v1/databases/{new.name}")
    new.define(SCHEMA)
    for query in writes:
        new.write(query)
    return new


def people(count: int) -> Database:
    """A chain of people, each knowing the next."""
    new = graph()
    for number in range(1, count + 1):
        new.write(f'insert $p isa person, has name "p{number}";')
    for number in range(1, count):
        new.write(
            f'match $a isa person, has name "p{number}"; $b isa person, has name "p{number + 1}";'
            " insert knows (source: $a, target: $b), has since 2020;"
        )
    return new


@probe
def property_graph():
    g = people(2)
    query = (
        "match $k isa knows (source: $a, target: $b), has since $s; $a has name $n;"
        ' $b has name $m; fetch { "from": $n, "to": $m, "since": $s };'
    )
    assert g.read(query) == [{"from": "p1", "to": "p2", "since": 2020}]


@probe
def typed_schema():
    g = people(2)
    refused(
        lambda: g.write('insert $p isa person, has name "x", has age "old";'),
        "expects values of type 'integer'",
    )
    refused(
        lambda: g.write('match $k isa knows; insert $k has since "today";'),
        "expects values of type 'integer'",
    )


@probe
def constraints():
    g = graph('insert $p isa person, has name "a";')
    refused(lambda: g.write('insert $p isa person, has name "a";'), "'@unique' has been violated")
    refused(lambda: g.write("insert $p isa person;"), "'@card(1..1)' has been violated")
    refused(
        lambda: g.write('insert $p isa person, has name "b", has age 200;'),
        "'@range(0..150)' has been violated",
    )


@probe
def nested_values():
    g = graph()
    g.define("define attribute tag value string; entity bag, owns tag @card(0..);")
    refused(lambda: g.write('insert $b isa bag, has tag[] ["x"];'), "not yet implemented")
    # The schema takes a list declaration, but no list can be written.
    g.define("define entity box, owns tag[];")
    refused(lambda: g.write('insert $b isa box, has tag[] ["x"];'), "not yet implemented")
    # Several values of one attribute are a set, not a list.
    g.write('insert $b isa bag, has tag "x", has tag "x", has tag "y";')
    assert g.count("$b isa bag, has tag $t") == 2


@probe
def temporal_spatial():
    g = graph()
    g.define(
        "define attribute day value date; attribute moment value datetime;"
        " attribute span value duration; entity event, owns day, owns moment, owns span;"
    )
    g.write("insert $e isa event, has day 2026-12-27, has moment 2026-12-27T10:00, has span P2D;")
    query = "match $e isa event, has day $d; $d > 2026-01-01; select $d;"
    assert g.read(query) == [{"d": "2026-12-27"}]
    refused(lambda: g.define("define attribute place value point;"), "'point' was not found")


@probe
def variable_length_paths():
    g = people(5)
    # A recursive function follows any number of hops. The hop limit is counted by hand.
    query = """
    with fun reach($x: person, $left: integer) -> { person }:
      match $left > 0;
        { knows (source: $x, target: $y); } or
        { knows (source: $x, target: $z); let $less = $left - 1; let $y in reach($z, $less); };
      return { $y };
    match $p isa person, has name "p1"; let $r in reach($p, 3); $r has name $n; select $n;
    """
    assert sorted(row["n"] for row in g.read(query)) == ["p2", "p3", "p4"]


@probe
def user_functions():
    g = graph()
    g.define("define fun twice($x: integer) -> integer: match let $y = $x * 2; return first $y;")
    assert g.read("match let $r = twice(21); select $r;") == [{"r": 42}]


@probe
def graph_algorithms():
    g = people(2)
    for name in ("pagerank", "connected_components", "louvain"):
        query = f"match $p isa person; let $x = {name}($p); select $x;"
        refused(lambda query=query: g.read(query), f"Could not resolve function with name '{name}'")


@probe
def acid():
    g = graph()
    transaction = g.open()
    g.step(transaction, "query", 'insert $p isa person, has name "a";')
    g.step(transaction, "query", 'insert $p isa person, has name "b";')
    assert g.count("$p isa person") == 0  # not visible before the commit
    g.step(transaction, "rollback")
    assert g.count("$p isa person") == 0
    transaction = g.open()
    g.step(transaction, "query", 'insert $p isa person, has name "a";')
    g.step(transaction, "query", 'insert $p isa person, has name "b";')
    g.step(transaction, "commit")
    assert g.count("$p isa person") == 2


@probe
def isolation_level():
    g = graph('insert $p isa person, has name "a";')
    reader = g.open("read")
    first, second = g.open(), g.open()
    count = "match $p isa person; reduce $count = count;"
    for number, one in enumerate((first, second)):
        assert g.step(one, "query", count) == [{"count": 1}]
        g.step(one, "query", f'insert $p isa person, has name "n{number}";')
    g.step(first, "commit")
    g.step(second, "commit")  # write skew goes through: the isolation is not serializable
    assert g.step(reader, "query", count) == [{"count": 1}]  # the snapshot does not move
    assert g.count("$p isa person") == 3


@probe
def concurrent_writers():
    g = graph()
    first, second = g.open(), g.open()
    g.step(first, "query", 'insert $p isa person, has name "a";')
    g.step(second, "query", 'insert $p isa person, has name "b";')
    g.step(second, "commit")
    g.step(first, "commit")
    assert g.count("$p isa person") == 2


def published(name: str, inner: int) -> int:
    listing = ["docker", "port", name, str(inner)]
    found = subprocess.run(listing, check=True, capture_output=True, text=True).stdout
    return int(found.split()[0].rsplit(":", 1)[1])


@contextmanager
def serving(*options: str, docker: tuple[str, ...] = (), scheme: str = "http"):
    with container(IMAGE, 8000, *docker, command=(*OPTIONS, *options)) as (name, at):
        wait_until(lambda: Client(at, scheme=scheme), 60)
        yield name, at


@probe
def on_disk():
    # docker restart keeps the container's files.
    with container(IMAGE, 8000, command=OPTIONS) as (name, at):
        wait_until(lambda: Client(at), 60)
        g = graph('insert $p isa person, has name "kept";', client=Client(at))
        listing = ["docker", "exec", name, "find", "/var/lib/typedb/data", "-name", "MANIFEST-*"]
        assert subprocess.run(listing, check=True, capture_output=True, text=True).stdout
        subprocess.run(["docker", "restart", name], check=True, capture_output=True)
        at = published(name, 8000)
        wait_until(lambda: Client(at), 60)
        query = "match $p isa person, has name $n; select $n;"
        assert Database(Client(at), g.name).read(query) == [{"n": "kept"}]


@probe
def server():
    assert db.call("GET", "/v1/version") == {"distribution": "TypeDB CE", "version": VERSION}


@probe
def container_image():
    assert db.call("GET", "/v1/version")  # every probe here runs in the published image


@probe
def http_api():
    g = graph()
    assert g.read("match let $x = 40 + 2; select $x;") == [{"x": 42}]


@probe
def authentication():
    at = published(box, 8000)
    refused(lambda: Client(at, password="wrong"), "401")
    anonymous = Client(at)
    anonymous.token = ""
    refused(lambda: anonymous.call("GET", "/v1/databases"), "401")


@probe
def role_based_access():
    g = graph('insert $p isa person, has name "a";')
    db.call("POST", "/v1/users/bob", {"password": "pw"})
    bob = Client(port, "bob", "pw")
    refused(lambda: bob.call("POST", "/v1/users/eve", {"password": "pw"}), "not permitted")
    # Every other right is the same as the administrator's, on every database.
    theirs = Database(bob, g.name)
    theirs.write('insert $p isa person, has name "b";')
    assert g.count("$p isa person") == 2
    bob.call("POST", "/v1/databases/bobs")
    bob.call("DELETE", f"/v1/databases/{g.name}")
    assert g.name not in str(db.call("GET", "/v1/databases"))


def console(*commands: str) -> str:
    run = ["docker", "exec", box, "/tmp/console/typedb", "console", "--address", "127.0.0.1:1729"]
    run += ["--tls-disabled", "--username", "admin", "--password", "password"]
    for command in commands:
        run += ["--command", command]
    done = subprocess.run(run, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr + done.stdout
    return done.stdout + done.stderr


def install_console() -> None:
    """common.download() cannot be used: the repository refuses urllib's default user agent."""
    name = f"typedb-console-linux-{ARCH}"
    url = (
        f"https://repo.typedb.com/public/public-release/raw/names/{name}/versions/{VERSION}/"
        f"{name}-{VERSION}.tar.gz"
    )
    packed_file = download(url, CONSOLE_SHA256[ARCH])
    with tempfile.TemporaryDirectory() as folder:
        with tarfile.open(packed_file) as packed:
            packed.extractall(folder, filter="data")
        copy = ["docker", "cp", f"{folder}/{name}-{VERSION}", f"{box}:/tmp/console"]
        subprocess.run(copy, check=True, capture_output=True)


@probe
def command_line():
    g = graph()
    assert g.name in console("database list")


def backup(source: Database) -> Database:
    """Exports to a TypeQL schema file and a data file, and imports them as a new database."""
    copy = Database()
    files = f"/tmp/{copy.name}.tql /tmp/{copy.name}.typedb"
    console(f"database export {source.name} {files}")
    console(f"database import {copy.name} {files}")
    return copy


@probe
def export():
    copy = backup(people(3))
    assert copy.count("$p isa person") == 3 and copy.count("$k isa knows, has since 2020") == 2


@probe
def online_backup():
    g = graph()
    g.define("define entity left; entity right;")
    stop, written = threading.Event(), [0]

    def write():
        while not stop.is_set():
            g.write("insert $a isa left; $b isa right;")
            written[0] += 1

    writer = threading.Thread(target=write)
    writer.start()
    try:
        wait_until(lambda: written[0] > 20)
        before = written[0]
        copy = backup(g)
        during = written[0] - before
    finally:
        stop.set()
        writer.join()
    # Writes went on during the export, and each is in the copy as a whole or not at all.
    lefts, rights = copy.count("$a isa left"), copy.count("$b isa right")
    assert during > 0 and lefts == rights >= before, (during, lefts, rights)


@probe
def metrics():
    with serving(docker=("-p", "127.0.0.1::4104")) as (name, _):
        url = f"http://127.0.0.1:{published(name, 4104)}/diagnostics"
        text = urllib.request.urlopen(url, timeout=10).read().decode()
        assert "# TYPE typedb_build_info gauge" in text and f'version="{VERSION}"' in text


@probe
def encryption_in_transit():
    with tempfile.TemporaryDirectory() as folder:
        subprocess.run(
            ["openssl", "req", "-new", "-x509", "-days", "1", "-nodes", "-subj", "/CN=localhost",
             "-newkey", "rsa:2048", "-keyout", f"{folder}/key.pem", "-out", f"{folder}/crt.pem"],
            check=True, capture_output=True,
        )  # fmt: skip
        options = (
            "--server.encryption.enabled=true",
            "--server.encryption.certificate=/certs/crt.pem",
            "--server.encryption.certificate-key=/certs/key.pem",
        )
        mount = ("-v", f"{folder}:/certs:ro")
        with serving(*options, docker=mount, scheme="https") as (_, at):
            assert Client(at, scheme="https").call("GET", "/v1/version")["version"] == VERSION
            refused(lambda: Client(at), *PLAIN_TEXT)


if __name__ == "__main__":
    with serving() as (box, port):
        db = Client(port)
        install_console()
        main("TypeDB", VERSION)
