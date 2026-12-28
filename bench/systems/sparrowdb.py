# /// script
# requires-python = ">=3.12"
# dependencies = ["nodejs-wheel-binaries==24.19.0"]
# ///
"""SparrowDB, as the released Node.js library and command, whose Linux builds are for x86-64 only.
The sparrowdb package on PyPI is another project.
Python talks to one Node.js process over a pipe."""

import csv
import hashlib
import json
import subprocess
import tarfile
import threading
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import nodejs_wheel

from bench.system import CYPHER, Client, System, Unsupported, folder_size, run

VERSION = "0.1.27"
PACKAGE = (
    f"https://registry.npmjs.org/sparrowdb/-/sparrowdb-{VERSION}.tgz",
    "297f1ff6bd154acd87a95162150acdf6ec20ec14cd35318092a79ad25708214e",
)
PROGRAM = (
    f"https://github.com/ryaker/SparrowDB/releases/download/v{VERSION}/"
    f"sparrowdb-{VERSION}-linux-x86_64.tar.gz",
    "8d1ab9f1aa3c5f3809ea6530d6f4e342754fb3a5bbc2c470e0b3176a073b4b38",
)
# One request and one reply per line.
BRIDGE = """
const { SparrowDB } = require(process.argv[1])
const db = SparrowDB.open(process.argv[2])
require('readline').createInterface({ input: process.stdin }).on('line', line => {
  const [method, ...given] = JSON.parse(line)
  let reply
  try {
    reply = { value: db[method](...given) ?? null }
  } catch (error) {
    reply = { error: error.message }
  }
  console.log(JSON.stringify(reply))
})
"""


def unpacked(url: str, sha256: str, folder: Path) -> Path:
    with urllib.request.urlopen(url, timeout=300) as response:
        data = response.read()
    assert hashlib.sha256(data).hexdigest() == sha256, f"unexpected content at {url}"
    folder.mkdir()
    (folder / "archive").write_bytes(data)
    with tarfile.open(folder / "archive") as packed:
        packed.extractall(folder, filter="data")
    return folder


class Node:
    """The Node.js process that has the database open. Only one process can have it open."""

    def __init__(self, package: Path, database: Path):
        node = Path(nodejs_wheel.__file__).parent / "bin" / "node"
        self.process = subprocess.Popen(
            [node, "-e", BRIDGE, package, database],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.lock = threading.Lock()

    def call(self, method: str, *given: object):
        with self.lock:
            self.process.stdin.write(json.dumps([method, *given]) + "\n")
            self.process.stdin.flush()
            line = self.process.stdout.readline()
        if not line:
            raise RuntimeError(f"the Node.js process ended with code {self.process.wait()}")
        reply = json.loads(line)
        if "error" in reply:
            raise RuntimeError(reply["error"])
        return reply["value"]

    def rows(self, query: str) -> list[dict]:
        # Columns come back in no fixed order, so they are taken by name.
        return self.call("execute", query)["rows"]

    def stop(self) -> None:
        self.process.stdin.close()
        self.process.wait(timeout=60)


def filled(query: str, **values: int) -> str:
    """The query with numbers in the place of its parameters. The Node.js documentation says that
    parameters are only planned, and to put numbers in the text until then."""
    for name, value in values.items():
        query = query.replace(f"${name}", str(int(value)))
    return query


class Graph(Client):
    def __init__(self, node: Node):
        self.node = node

    def totals(self):
        [people] = self.node.rows("MATCH (p:Person) RETURN count(p), sum(p.age)")
        # sum() and every other aggregate over a relationship property gives 0, so the years are
        # returned one by one and added here.
        found = self.node.rows("MATCH (:Person)-[k:KNOWS]->(:Person) RETURN k.since")
        years = [row["k.since"] for row in found]
        return [people["count(p)"], people["sum(p.age)"], len(years), sum(years)]

    def lookup(self, id):
        [row] = self.node.rows(filled(CYPHER["lookup"], id=id))
        return [row["p.name"], row["p.age"], row["p.city"]]

    def within(self, id, steps):
        # One step is written as *1..1, because a plain -[:KNOWS]-> reads every person. WITH
        # DISTINCT and count(DISTINCT) are refused, and aggregates over a path of variable length
        # give null. The database returns the distinct ids, which are counted here.
        query = (
            f"MATCH (a:Person {{id: $id}})-[:KNOWS*1..{steps}]->(b:Person) WHERE b.id <> $id "
            "RETURN DISTINCT b.id"
        )
        ids = [row["b.id"] for row in self.node.rows(filled(query, id=id))]
        return [len(ids), sum(ids)]

    def by_city(self, low, high):
        found = self.node.rows(filled(CYPHER["aggregate"], low=low, high=high))
        return [[row["city"], row["count(p)"], row["sum(p.age)"]] for row in found]

    def distance(self, source, target):
        query = (
            "MATCH (a:Person {id: $source}), (b:Person {id: $target}) "
            "RETURN shortestPath((a)-[:KNOWS*]->(b))"
        )
        found = self.node.rows(filled(query, source=source, target=target))
        return next(iter(found[0].values())) if found else None

    def write_one(self, row):
        raise Unsupported(
            "No Cypher statement adds a person together with a relationship to an existing person, "
            "and queries inside a transaction are not available yet in the Node.js library."
        )

    def write_many(self, rows):
        raise Unsupported(
            "No statement adds many people who each know an existing person, and queries inside a "
            "transaction are not available yet in the Node.js library."
        )


class SparrowDB(System):
    name = "SparrowDB"
    version = "0.1.27"
    kind = "embedded"
    platform = "linux/amd64"
    client = "Node.js library, sparrowdb 0.1.27, called from Python over a pipe, queries in Cypher"
    loader = (
        "sparrowdb bulk-import for people, CREATE INDEX, one MATCH ... CREATE statement for each "
        "relationship, then checkpoint"
    )
    defaults = "Every commit is written to a log that is synced to disk before it is confirmed."
    sync = "default"
    synced = "This is the default: each commit syncs the write-ahead log."
    note = (
        "The released library for this system is the one for Node.js, so each request also crosses "
        "a pipe from Python. Numbers are part of the query text, because the library's "
        "documentation lists parameters as planned. Ids reached in a traversal and the "
        "years of relationships are added up outside the database, which gives no result for "
        "those sums. The bulk importer drops properties of relationships, so relationships are "
        "created one by one. Its shortestPath gives no result for paths of more than ten steps; "
        "the longest one here has six."
    )

    def convert(self, people, knows, folder):
        self.package = unpacked(*PACKAGE, folder / "node") / "package"
        self.program = unpacked(*PROGRAM, folder / "command") / "sparrowdb"
        return people, knows

    @contextmanager
    def running(self, folder, synced):
        self.folder, self.node = folder, None
        try:
            yield
        finally:
            if self.node:
                self.node.stop()

    def load(self, people, knows):
        database = self.folder / "people"
        run(
            self.program,
            "bulk-import",
            "--db",
            database,
            "--nodes",
            people,
            "--node-label",
            "Person",
        )
        self.node = Node(self.package, database)
        self.node.rows("CREATE INDEX ON :Person(id)")
        with knows.open() as source:
            for row in csv.DictReader(source):
                self.node.rows(
                    f"MATCH (a:Person {{id: {int(row['source'])}}}), "
                    f"(b:Person {{id: {int(row['target'])}}}) "
                    f"CREATE (a)-[:KNOWS {{since: {int(row['since'])}}}]->(b)"
                )
        self.node.call("checkpoint")

    def connect(self):
        return Graph(self.node)

    def disk(self):
        self.node.call("checkpoint")
        return folder_size(self.folder)


SYSTEM = SparrowDB
