# /// script
# requires-python = ">=3.12"
# dependencies = ["httpx==0.28.1"]
# ///
"""Omnigraph. The published server image is for amd64 only.

The files are loaded by the command line into the cluster before the server starts, because
`load csv`, the documented fast path for a first load, reads local files only without a server."""

import json
import shutil
from contextlib import contextmanager
from pathlib import Path

import httpx

from bench.system import Client, Retry, System, Unsupported, container, docker, port_of, size_inside
from probes.common import wait_until

VERSION = "0.18.1"
IMAGE = (
    f"modernrelay/omnigraph-server:v{VERSION}"
    "@sha256:fbee2876c288c26b5b42f22f3562d3522247aa2f6734631e3f20a25063021e68"
)
TOKEN = "admin-secret"
ROOT = "/var/lib/omnigraph/root"
TARGET = ("--target", ROOT, "--graph", "g", "--as", "act-admin")

CLUSTER = """version: 1
graphs:
  g:
    schema: schema.pg
    external_blobs:
      allow:
        - base: file:///data/
          scope: embedded_only
policies:
  graph-access:
    file: policy.yaml
    applies_to: [g]
"""
POLICY = """version: 1
groups:
  admins: [act-admin]
rules:
  - id: admins-data
    allow:
      actors: { group: admins }
      actions: [read, change]
      branch_scope: any
  - id: admins-maintain
    allow:
      actors: { group: admins }
      actions: [maintain]
      branch_scope: any
"""
# The key is the index on the id.
SCHEMA = """node Person {
  id: I64 @key
  name: String
  age: I32
  city: String
}
edge Knows: Person -> Person {
  since: I32
}
"""
# Creates the empty cluster, waits until it is loaded, then serves it.
START = (
    f"mkdir {ROOT} && omnigraph cluster apply --config /cfg --target {ROOT} --as act-admin"
    " && touch /tmp/applied && while [ ! -e /tmp/serve ]; do sleep 0.1; done &&"
    f" exec omnigraph-server --cluster {ROOT} --bind 0.0.0.0:8080"
)

LOOKUP = """query q($id: I64) {
  match { $p: Person { id: $id } }
  return { $p.name, $p.age, $p.city }
}"""
# A traversal gives each person once, however many paths lead there.
WITHIN = """query q($id: I64) {{
  match {{ $a: Person {{ id: $id }}  $a knows{hops} $b  $b.id != $id }}
  return {{ count($b) as people, sum($b.id) as total }}
}}"""
BY_CITY = """query q($low: I32, $high: I32) {
  match { $p: Person  $p.age >= $low  $p.age < $high }
  return { $p.city as city, count($p) as people, sum($p.age) as ages }
  order { city asc }
}"""
COUNT_PEOPLE = "query q() { match { $p: Person } return { count($p) as n, sum($p.age) as s } }"
COUNT_KNOWS = """query q() {
  match { $a: Person  $a $k:knows $b }
  return { count($k.since) as n, sum($k.since) as s }
}"""
ADD = """query m($id: I64, $me: String, $name: String, $age: I32, $city: String,
        $friend: String, $since: I32) {
  insert Person { id: $id, name: $name, age: $age, city: $city }
  insert Knows { from: $me, to: $friend, since: $since }
}"""


class Graph(Client):
    def __init__(self, url: str):
        headers = {"Authorization": f"Bearer {TOKEN}", "Omnigraph-Http-Api": "0.14"}
        self.http = httpx.Client(base_url=url, headers=headers, timeout=1200)

    def post(self, what: str, body: dict) -> dict:
        reply = self.http.post(f"/graphs/g/{what}", json=body)
        # The server asks for another try with Retry-After, when it has no room for a write.
        if reply.status_code in (429, 503) and "Retry-After" in reply.headers:
            raise Retry(reply.text)
        if reply.status_code != 200:
            raise RuntimeError(f"{reply.status_code} {reply.text[:600]}")
        return reply.json()

    def rows(self, query: str, **params) -> list[list]:
        reply = self.post("query", {"query": query, "params": params})
        # A null is left out of its row.
        return [[row.get(column) for column in reply["columns"]] for row in reply["rows"]]

    def totals(self):
        return [*self.rows(COUNT_PEOPLE)[0], *self.rows(COUNT_KNOWS)[0]]

    def lookup(self, id):
        [row] = self.rows(LOOKUP, id=id)
        return row

    def within(self, id, steps):
        hops = "" if steps == 1 else f"{{1,{steps}}}"
        [[count, total]] = self.rows(WITHIN.format(hops=hops), id=id)
        return [count, total or 0]

    def by_city(self, low, high):
        return self.rows(BY_CITY, low=low, high=high)

    def distance(self, source, target):
        raise Unsupported(
            "Omnigraph has no shortest path query, and a query cannot return how many steps "
            "a traversal took."
        )

    def write_one(self, row):
        ends = {"me": str(row["id"]), "friend": str(row["friend"])}
        self.post("mutate", {"query": ADD, "params": {**row, **ends}})

    def write_many(self, rows):
        """One load request is one commit. Appending refuses an id that exists."""
        lines = []
        for row in rows:
            person = {key: row[key] for key in ("id", "name", "age", "city")}
            lines.append({"type": "Person", "data": person})
        for row in rows:
            ends = {"from": str(row["id"]), "to": str(row["friend"])}
            lines.append({"edge": "Knows", **ends, "data": {"since": row["since"]}})
        data = "".join(json.dumps(line) + "\n" for line in lines)
        self.post("load", {"data": data, "mode": "append"})

    def close(self):
        self.http.close()


class Omnigraph(System):
    name = "Omnigraph"
    version = "0.18.1"
    kind = "server"
    client = "HTTP API, httpx 0.28.1"
    loader = "load csv in overwrite mode from the command line, then optimize, which indexes"
    defaults = "A confirmed commit survives a crash of the process, not necessarily a power loss."
    sync = "none"
    synced = "The local folder is written without fsync, and no setting changes that."
    note = (
        "The files are loaded before the server starts, so its start is part of the load time. "
        "Batched writes are sent as one load request. Every write slows down later requests until "
        "optimize runs, which has to be asked for. It runs once, after loading, so the single "
        "writes and the mixed workload include this slowdown."
    )
    platform = "linux/amd64"

    def convert(self, people, knows, folder):
        self.files = folder
        folder.chmod(0o755)
        for file in (people, knows):
            shutil.copyfile(file, folder / file.name)
            (folder / file.name).chmod(0o644)
        return folder / people.name, folder / knows.name

    @contextmanager
    def running(self, folder: Path, synced):
        for name, text in {
            "cluster.yaml": CLUSTER,
            "policy.yaml": POLICY,
            "schema.pg": SCHEMA,
        }.items():
            (folder / name).write_text(text)
            (folder / name).chmod(0o644)
        folder.chmod(0o755)
        options = ["--platform", self.platform, "--entrypoint", "sh"]
        options += ["-v", f"{folder}:/cfg:ro", "-v", f"{self.files}:/data:ro"]
        tokens = json.dumps({"act-admin": TOKEN})
        options += ["-e", f"OMNIGRAPH_SERVER_BEARER_TOKENS_JSON={tokens}"]
        with container(IMAGE, *options, ports=(8080,), command=("-c", START)) as self.box:
            self.url = f"http://127.0.0.1:{port_of(self.box, 8080)}"
            wait_until(lambda: self.exec("ls", "/tmp/applied"), 120)
            yield

    def exec(self, *command: str) -> str:
        return docker("exec", "-w", "/tmp", self.box, *command)

    def direct(self, *command: str) -> None:
        """A command on the folder, while no server runs. It keeps the cluster locked."""
        self.exec("omnigraph", command[0], *TARGET, *command[1:])
        lock = json.loads(self.exec("cat", f"{ROOT}/__cluster/lock.json"))["lock_id"]
        self.exec("omnigraph", "cluster", "force-unlock", "--target", ROOT, lock)

    def load(self, people, knows):
        # A statement refuses a file over 32 MiB or work over 150 MiB unless it is allowed
        # more. The documentation says to raise these for large loads.
        largest = max(people.stat().st_size, knows.stat().st_size, 2**25)
        allow = ["--set", "query_memory_bytes=2147483648"]
        allow += ["--set", f"load_source_max_bytes={largest}"]
        for file, kind in ((people, "node:Person"), (knows, "edge:Knows")):
            statement = f'load csv "file:///data/{file.name}" into {kind} mode overwrite header'
            self.direct("mutate", *allow, "-e", statement)
        self.direct("optimize")
        self.exec("touch", "/tmp/serve")
        ready = f"{self.url}/readyz"
        wait_until(lambda: httpx.get(ready).json()["status"] == "serving", 120)

    def connect(self):
        return Graph(self.url)

    def disk(self):
        return size_inside(self.box, ROOT)


SYSTEM = Omnigraph
