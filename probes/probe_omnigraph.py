# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Confirms Omnigraph features by running them. Needs Docker: uv run probes/probe_omnigraph.py"""

import json
import ssl
import subprocess
import tempfile
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from common import container, main, probe, refused, wait_until

VERSION = "0.18.1"
IMAGE = (
    f"modernrelay/omnigraph-server:v{VERSION}"
    "@sha256:fbee2876c288c26b5b42f22f3562d3522247aa2f6734631e3f20a25063021e68"
)
TOKENS = {"act-admin": "admin-secret", "act-reader": "reader-secret"}

CLUSTER = """version: 1
graphs:
  g:
    schema: schema.pg
policies:
  graph-access:
    file: policy.yaml
    applies_to: [g]
"""
SCHEMA = """node Person {
  name: String @key
  age: I32?
  email: String? @unique
  code: String? @check(code, "^[A-Z]+$")
  tags: [String]?
  born: Date?
  bio: String? @index
  embedding: Vector(2)? @index
  @range(age, 0..150)
}
edge Knows: Person -> Person
edge Boss: Person -> Person @card(0..1)
"""
POLICY = """version: 1
groups:
  admins: [act-admin]
  readers: [act-reader]
rules:
  - id: admins-data
    allow:
      actors: { group: admins }
      actions: [read, export, change]
      branch_scope: any
  - id: admins-branches
    allow:
      actors: { group: admins }
      actions: [branch_create, branch_delete, branch_merge]
      target_branch_scope: any
  - id: readers-read
    allow:
      actors: { group: readers }
      actions: [read]
      branch_scope: any
"""
# A standalone graph, used by the command line without a server.
LOCAL_SCHEMA = """node P {
  name: String @key
  age: I32? @index
  v: Vector(2)? @index
  bio: String? @index
  plain: String?
}
"""
PEOPLE = """
query seed() {
  insert Person { name: "a", age: 30, email: "a@x", tags: ["x", "y"], born: date("2000-01-02"),
    bio: "one graph among many other words here", embedding: [1.0, 0.0] }
  insert Person { name: "b", bio: "graph databases store a graph", embedding: [0.0, 1.0] }
  insert Person { name: "c", bio: "cooking" }
  insert Person { name: "d" }
}
"""
FRIENDS = """
query friends() {
  insert Knows { from: "a", to: "b" }
  insert Knows { from: "b", to: "c" }
  insert Knows { from: "c", to: "d" }
}
"""
# The server starts on the applied cluster, which is created on the first start only.
START = (
    "if [ ! -e /var/lib/omnigraph/root ]; then mkdir /var/lib/omnigraph/root &&"
    " omnigraph cluster apply --config /cfg --target /var/lib/omnigraph/root --as act-admin"
    " || exit 1; fi;"
    " exec omnigraph-server --cluster /var/lib/omnigraph/root --bind 0.0.0.0:8080"
)
folder: Path


def published(name: str) -> int:
    listing = ["docker", "port", name, "8080"]
    address = subprocess.run(listing, check=True, capture_output=True, text=True).stdout
    return int(address.split()[0].rsplit(":", 1)[1])


class Server:
    def __init__(self, name: str):
        self.name = name

    def request(self, path: str, body: dict | None = None, token="admin-secret", raw=False):
        url = f"http://127.0.0.1:{published(self.name)}{path}"
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if path != "/mcp":
            headers["Omnigraph-Http-Api"] = "0.14"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(url, data, headers)
        try:
            with urllib.request.urlopen(request, timeout=60) as reply:
                content = reply.read().decode()
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"{error.code} {error.read().decode()}") from None
        return content if raw else json.loads(content)

    def query(self, source: str, **body) -> dict:
        return self.request("/graphs/g/query", {"query": source, **body})

    def rows(self, match: str, returns: str, rest: str = "", **body) -> list[list]:
        source = f"query q() {{ match {{ {match} }} return {{ {returns} }} {rest} }}"
        reply = self.query(source, **body)
        return [[row[column] for column in reply["columns"]] for row in reply["rows"]]

    def mutate(self, statements: str, token="admin-secret", **body) -> dict:
        source = f"query m() {{ {statements} }}"
        return self.request("/graphs/g/mutate", {"query": source, **body}, token)

    def people(self, **body) -> int:
        return self.rows("$p: Person", "count($p) as n", **body)[0][0]


db: Server


@contextmanager
def omnigraph():
    options = ["--platform", "linux/amd64", "--entrypoint", "sh"]
    options += ["-v", f"{folder}:/cfg:ro"]
    options += ["-e", f"OMNIGRAPH_SERVER_BEARER_TOKENS_JSON={json.dumps(TOKENS)}"]
    with container(IMAGE, 8080, *options, command=("-c", START)) as (name, _):
        running = Server(name)
        wait_until(lambda: running.request("/readyz")["status"] == "serving", 120)
        running.request("/graphs/g/mutate", {"query": PEOPLE})
        running.request("/graphs/g/mutate", {"query": FRIENDS})
        yield running


def cli(*arguments: str) -> str:
    command = ["docker", "exec", "-w", "/tmp", db.name, "omnigraph", *arguments]
    done = subprocess.run(command, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr + done.stdout
    return done.stdout


def local_rows(source: str) -> list[dict]:
    reply = cli("query", "--target", "./s.omni", "-e", source, "--format", "json")
    return json.loads(reply)["rows"]


def local_graph() -> None:
    """A graph in a folder, loaded and indexed with the command line."""
    cli("init", "--schema", "/cfg/local.pg", "./s.omni")
    cli("load", "--data", "/cfg/local.jsonl", "--mode", "append", "--target", "./s.omni")
    cli("optimize", "--target", "./s.omni")


def indexes() -> dict:
    status = json.loads(cli("index", "status", "--target", "./s.omni", "--json"))
    return {(i["property"], i["kind"]): i["state"] for i in status["indexes"]}


@probe
def property_graph():
    db.mutate('insert Person { name: "pg", age: 1 }')
    assert db.rows('$a: Person { name: "a" }\n $a knows $b', "$a.age, $b.name") == [[30, "b"]]


@probe
def typed_schema():
    refused(lambda: db.mutate('insert Person { name: "t", age: "old" }'), "has type I32?")
    refused(lambda: db.mutate('insert Person { name: "t", nope: 1 }'), "has no property `nope`")


@probe
def constraints():
    refused(lambda: db.mutate('insert Person { name: "k", email: "a@x" }'), "@unique violation")
    refused(lambda: db.mutate('insert Person { name: "k", age: 500 }'), "@range violation")
    refused(lambda: db.mutate('insert Person { name: "k", code: "x1" }'), "@check violation")
    two = 'insert Boss { from: "a", to: "b" } insert Boss { from: "a", to: "c" }'
    refused(lambda: db.mutate(two), "@card violation")


def schema_is_refused(property_type: str, reason: str) -> None:
    """The schema checker does not know this property type."""
    (folder / "bad.pg").write_text(f"node N {{ name: String @key\n x: {property_type} }}\n")
    refused(lambda: cli("init", "--schema", "/cfg/bad.pg", "./bad.omni"), reason)


@probe
def nested_values():
    assert db.rows('$p: Person { name: "a" }', "$p.tags") == [[["x", "y"]]]
    schema_is_refused("Map", "expected core_type")
    schema_is_refused("[[I32]]", "expected base_type")


@probe
def temporal_spatial():
    assert db.rows('$p: Person { name: "a" }\n $p.born > date("1999-01-01")', "$p.born") == [
        ["2000-01-02"]
    ]
    schema_is_refused("Point", "expected core_type")


@probe
def variable_length_paths():
    match = '$a: Person { name: "a" }\n $a knows{1,2} $b'
    assert db.rows(match, "$b.name", "order { $b.name asc }") == [["b"], ["c"]]
    # An upper bound is required.
    refused(lambda: db.rows("$a: Person\n $a knows{1,} $b", "$b.name"), "unbounded traversal")


@probe
def full_text_index():
    ranking = 'order { bm25($p.bio, "graph") desc } limit 5'
    assert db.rows("$p: Person", "$p.name", ranking) == [["b"], ["a"]]
    assert indexes()["bio", "full_text"] == "current"
    refused(lambda: local_rows('query q() { match { $p: P\n search($p.plain, "x") }'
                               " return { $p.name } }"), "T27")  # fmt: skip


@probe
def vector_index():
    assert indexes()["v", "vector"] == "current"
    query = "query q() { match { $p: P } return { $p.name }"
    query += " order { nearest($p.v, [7.0, 1.0]) } limit 1 }"
    assert local_rows(query) == [{"p.name": "n7"}]
    # The plan searches a number of the index's partitions.
    assert "nprobes" in cli("query", "--target", "./s.omni", "-e", "explain " + query)


@probe
def graph_vector_queries():
    source = "query q($v: Vector(2)) { match { $p: Person\n $p knows $f }"
    source += " return { $p.name, $f.name } order { nearest($p.embedding, $v) } limit 1 }"
    reply = db.query(source, params={"v": [0.9, 0.1]})
    assert reply["rows"] == [{"p.name": "a", "f.name": "b"}]


@probe
def property_indexes():
    assert indexes()["age", "btree"] == "current"
    source = "explain query q() { match { $p: P\n $p.age > 590 } return { $p.name } }"
    plan = cli("query", "--target", "./s.omni", "-e", source, "--format", "json")
    assert "index_probe" in plan and "age_idx" in plan
    assert len(local_rows(source.removeprefix("explain "))) == 9


@probe
def query_plans():
    reply = db.query("explain query q() { match { $p: Person } return { $p.name } }")
    assert any(row["node"] == "Scan" for row in reply["rows"]), reply


@probe
def mcp_server():
    call = {"name": "query", "arguments": {"graph": "g"}}
    source = 'query q() { match { $p: Person { name: "a" } } return { $p.age } }'
    call["arguments"]["query"] = source
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
    result = db.request("/mcp", message)["result"]
    assert result["structuredContent"]["rows"] == [{"p.age": 30}], result


@probe
def on_disk():
    with omnigraph() as running:
        running.mutate('insert Person { name: "kept" }')
        restart = ["docker", "restart", "-t", "20", running.name]
        subprocess.run(restart, check=True, capture_output=True)
        wait_until(lambda: running.rows('$p: Person { name: "kept" }', "$p.name"), 120)


@probe
def time_travel():
    head = db.query("query q() { match { $p: Person } return { $p.name } }")["graph_commit_id"]
    before = db.people()
    db.mutate('insert Person { name: "later" }')
    assert db.people() == before + 1
    assert db.people(snapshot=head) == before


@probe
def branching():
    before = db.people()
    db.request("/graphs/g/branches", {"name": "feature", "from": "main"})
    db.mutate('insert Person { name: "onbranch" }', branch="feature")
    assert (db.people(), db.people(branch="feature")) == (before, before + 1)
    db.request("/graphs/g/branches/merge", {"source": "feature", "target": "main"})
    assert db.people() == before + 1


@probe
def acid():
    before = db.people()
    # The second statement fails, so the first one is not kept.
    both = 'insert Person { name: "t1" } insert Person { name: "t2", age: 900 }'
    refused(lambda: db.mutate(both), "@range violation")
    assert db.people() == before
    db.mutate('insert Person { name: "t1" } insert Person { name: "t2" }')
    assert db.people() == before + 2


@probe
def server():
    assert db.request("/healthz")["version"] == VERSION


@probe
def container_image():
    assert VERSION in cli("version")  # every probe runs in the published image


@probe
def bulk_import():
    before = db.people()
    lines = "".join(
        json.dumps({"type": "Person", "data": {"name": f"bulk{i}"}}) + "\n" for i in range(100)
    )
    db.request("/graphs/g/load", {"data": lines, "mode": "append"})
    assert db.people() == before + 100
    cli("init", "--schema", "/cfg/local.pg", "./csv.omni")
    statement = 'load csv "file:///cfg/people.csv" into node:P mode append header'
    cli("mutate", "--target", "./csv.omni", "-e", statement)
    query = "query q() { match { $p: P } return { $p.name } order { $p.name asc } }"
    out = cli("query", "--target", "./csv.omni", "-e", query, "--format", "json")
    assert json.loads(out)["rows"] == [{"p.name": "Ada"}, {"p.name": "Bo"}]


@probe
def export():
    text = db.request("/graphs/g/export", {}, raw=True)
    lines = [json.loads(line) for line in text.splitlines()]
    assert any(line.get("edge") == "Knows" and line["from"] == "a" for line in lines)
    assert any(line.get("type") == "Person" and line["data"]["name"] == "a" for line in lines)


@probe
def change_stream():
    cursor = db.request("/graphs/g/changes")["cursor"]
    db.mutate('insert Person { name: "watched" }')
    reply = db.request(f"/graphs/g/changes?cursor={cursor}")
    changes = [change for block in reply["blocks"] for change in block["changes"]]
    assert [(c["op"], c["id"]) for c in changes] == [("insert", "watched")]


@probe
def authentication():
    query = {"query": "query q() { match { $p: Person } return { $p.name } }"}
    refused(lambda: db.request("/graphs/g/query", query, token=None), "401")
    refused(lambda: db.request("/graphs/g/query", query, token="wrong"), "401")


@probe
def role_based_access():
    query = {"query": "query q() { match { $p: Person } return { $p.name } }"}
    assert db.request("/graphs/g/query", query, token="reader-secret")["row_count"] > 0
    refused(
        lambda: db.mutate('insert Person { name: "no" }', token="reader-secret"),
        "policy denied action 'change'",
    )


@probe
def audit_log():
    commit = db.mutate('insert Person { name: "audited" }')["commit"]["graph_commit_id"]
    listed = db.request("/graphs/g/commits")["commits"]
    [entry] = [c for c in listed if c["graph_commit_id"] == commit]
    assert entry["actor_id"] == "act-admin" and entry["created_at"] > 0


@probe
def encryption_in_transit():
    # The server has no TLS: a handshake with its only port fails.
    def handshake():
        context = ssl.create_default_context()
        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
        url = f"https://127.0.0.1:{published(db.name)}/healthz"
        urllib.request.urlopen(url, timeout=10, context=context)

    refused(handshake, "ssl")


@probe
def http_api():
    assert db.rows('$p: Person { name: "a" }', "$p.age") == [[30]]


@probe
def command_line():
    assert local_rows('query q() { match { $p: P { name: "n5" } } return { $p.age } }') == [
        {"p.age": 5}
    ]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary)
        files = {
            "cluster.yaml": CLUSTER,
            "schema.pg": SCHEMA,
            "policy.yaml": POLICY,
            "local.pg": LOCAL_SCHEMA,
            "people.csv": "name\nAda\nBo\n",
            "local.jsonl": "".join(
                json.dumps(
                    {
                        "type": "P",
                        "data": {"name": f"n{i}", "age": i, "v": [i, 1], "bio": f"word{i}"},
                    }
                )
                + "\n"
                for i in range(600)
            ),
        }
        for file, text in files.items():
            (folder / file).write_text(text)
        folder.chmod(0o755)
        with omnigraph() as db:
            local_graph()
            main("Omnigraph", VERSION)
