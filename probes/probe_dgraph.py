# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Confirms Dgraph features by running them. Needs Docker: uv run probes/probe_dgraph.py"""

import json
import re
import socket
import subprocess
import urllib.request
from contextlib import contextmanager
from urllib.error import HTTPError

from common import container, main, probe, refused, wait_until

VERSION = "25.5.2"
IMAGE = f"dgraph/dgraph:v{VERSION}"
QUIET = '--telemetry "reports=false; sentry=false;"'
# One container runs both processes: Zero coordinates, Alpha holds the data and answers.
START = (
    "printf 0123456789012345678901234567890123456789 > /tmp/acl;"
    f" dgraph zero {QUIET} > /tmp/zero.log 2>&1 &"
    f' exec dgraph alpha {QUIET} --security "whitelist=0.0.0.0/0"'
)
server_id: str
server_port: int
token: str | None = None


def call(path, body=None, kind="application/dql", port=None) -> dict:
    """One request to the HTTP API. Errors raise with the server's message."""
    headers = {"Content-Type": kind}
    if token:
        headers["X-Dgraph-AccessToken"] = token
    if isinstance(body, dict):
        body, headers["Content-Type"] = json.dumps(body), "application/json"
    url = f"http://127.0.0.1:{port or server_port}{path}"
    request = urllib.request.Request(url, None if body is None else body.encode(), headers)
    try:
        reply = json.loads(urllib.request.urlopen(request, timeout=60).read())
    except HTTPError as error:
        raise RuntimeError(f"{error.code} {error.read().decode()}") from None
    if isinstance(reply, dict) and reply.get("errors"):
        raise RuntimeError(str(reply["errors"]))
    return reply


def alter(schema: str, **options) -> None:
    call("/alter", schema, "application/rdf", **options)


def mutate(*triples: str, path: str = "/mutate?commitNow=true", **options) -> dict:
    body = "{ set {\n" + "\n".join(triples) + "\n} }"
    return call(path, body, "application/rdf", **options)


def query(text: str, path: str = "/query", **options) -> dict:
    return call(path, text, **options)["data"]


def fresh(*schema: str) -> None:
    """Empties the database, then declares the predicates."""
    call("/alter", {"drop_all": True})
    if schema:
        alter("\n".join(schema))


def admin(text: str, **options) -> dict:
    return call("/admin", {"query": text}, **options)["data"]


def inside(*command: str, name: str | None = None) -> str:
    """Runs a command in a container."""
    run = ["docker", "exec", name or server_id, *command]
    done = subprocess.run(run, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


def published(name: str) -> int:
    listing = ["docker", "port", name, "8080"]
    address = subprocess.run(listing, check=True, capture_output=True, text=True).stdout
    return int(address.split()[0].rsplit(":", 1)[1])


@contextmanager
def another(*flags: str):
    """A second server with its own flags. Gives the container and its port."""
    command = ("sh", "-c", " ".join([START, *flags]))
    with container(IMAGE, 8080, command=command) as (name, port):
        yield name, port


def ready(port=None) -> None:
    wait_until(lambda: call("/health", port=port)[0]["status"] == "healthy", 60)


# n1 to n5 in a row, and a long direct road from n1 to n5.
CHAIN = [f'_:n{i} <name> "n{i}" .' for i in range(1, 6)] + [
    *(f"_:n{i} <road> _:n{i + 1} (km=1) ." for i in range(1, 5)),
    "_:n1 <road> _:n5 (km=100) .",
]
CHAIN_SCHEMA = ("name: string @index(exact) .", "road: [uid] .", "next: [uid] .")
ENDS = 'a as var(func: eq(name, "n1")) b as var(func: eq(name, "n5"))'


@probe
def property_graph():
    fresh("name: string .", "knows: [uid] .")
    mutate(
        '_:a <name> "Ada" .',
        '_:a <dgraph.type> "Person" .',
        '_:b <name> "Bo" .',
        "_:a <knows> _:b (since=2020) .",
    )
    found = query("{ q(func: type(Person)) { name knows @facets { name } } }")["q"]
    assert found == [{"name": "Ada", "knows": [{"name": "Bo", "knows|since": 2020}]}]


@probe
def rdf():
    fresh()
    inside("sh", "-c", "printf '_:a <name> \"Ada\" .\\n' > /tmp/in.rdf")
    inside("sh", "-c", "cd /tmp && dgraph live -f in.rdf")
    assert query("{ q(func: has(name)) { name } }")["q"] == [{"name": "Ada"}]
    sparql = "SELECT ?s WHERE { ?s ?p ?o }"
    refused(lambda: call("/query", sparql, "application/sparql-query"), "Content-Type")


@probe
def typed_schema():
    fresh("name: string .", "age: int .", "type Person {\n name\n age\n}")
    refused(lambda: mutate('_:a <age> "many" .'), "invalid syntax")
    # A node type does not restrict what its nodes hold.
    mutate('_:a <dgraph.type> "Person" .', '_:a <other> "x" .')
    found = query("{ q(func: type(Person)) { name age other } }")["q"]
    assert found == [{"other": "x"}]


@probe
def constraints():
    fresh("email: string @unique @index(exact) @upsert .")
    mutate('_:a <email> "ada@example.org" .')
    refused(lambda: mutate('_:b <email> "ada@example.org" .'), "duplicate value")
    # There is no directive for a required value.
    refused(lambda: alter("name: string @required ."), "Invalid index specification")


@probe
def temporal_spatial():
    fresh("born: datetime @index(year) .", "at: geo @index(geo) .")
    point = "{'type':'Point','coordinates':[34,32]}"
    mutate('_:a <born> "2026-12-27T00:00:00Z" .', f'_:a <at> "{point}"^^<geo:geojson> .')
    refused(lambda: mutate('_:b <born> "soon" .'), "parsing time")
    assert query('{ q(func: gt(born, "2025-01-01")) { born } }')["q"]
    assert query("{ q(func: near(at, [34, 33], 120000)) { born } }")["q"]
    assert query("{ q(func: near(at, [34, 33], 100000)) { born } }")["q"] == []


@probe
def variable_length_paths():
    fresh(*CHAIN_SCHEMA)
    mutate(*CHAIN[:5], *(f"_:n{i} <next> _:n{i + 1} ." for i in range(1, 5)))
    found = query('{ q(func: eq(name, "n1")) @recurse(depth: 4) { name next } }')["q"]
    node, seen = found[0], []
    while "next" in node:
        node = node["next"][0]
        seen.append(node["name"])
    assert seen == ["n2", "n3", "n4"]


@probe
def shortest_paths():
    fresh(*CHAIN_SCHEMA)
    mutate(*CHAIN)
    for edge, names in (
        ("road", ["n1", "n5"]),
        ("road @facets(km)", [f"n{i}" for i in (1, 2, 3, 4, 5)]),
    ):
        text = (
            f"{{ {ENDS} p as shortest(from: uid(a), to: uid(b)) {{ {edge} }}"
            " q(func: uid(p)) { name } }"
        )
        assert [node["name"] for node in query(text)["q"]] == names


def vector_data() -> None:
    fresh('v: float32vector @index(hnsw(metric: "euclidean")) .', "name: string .", "next: [uid] .")
    mutate(
        '_:a <v> "[1.0, 0.0]" .',
        '_:b <v> "[0.0, 9.0]" .',
        '_:a <name> "first" .',
        '_:b <name> "second" .',
        "_:a <next> _:c .",
        '_:c <name> "neighbour" .',
    )


@probe
def vector_index():
    vector_data()
    found = query('{ q(func: similar_to(v, 1, "[1.0, 0.1]")) { name } }')["q"]
    assert found == [{"name": "first"}]


@probe
def graph_vector_queries():
    vector_data()
    found = query('{ q(func: similar_to(v, 1, "[1.0, 0.1]")) { next { name } } }')["q"]
    assert found == [{"next": [{"name": "neighbour"}]}]


@probe
def full_text_index():
    fresh("t: string @index(fulltext) .")
    mutate('_:a <t> "a long text that mentions a graph once among many other words" .')
    mutate('_:b <t> "Graph databases store graphs" .')
    mutate('_:c <t> "cooking" .')
    found = [row["t"] for row in query('{ q(func: alloftext(t, "GRAPH")) { t } }')["q"]]
    # Words are stemmed and matched, but the better match does not come first.
    assert [text[:1] for text in found] == ["a", "G"]


@probe
def property_indexes():
    fresh("age: int .")
    mutate(*(f'_:n{i} <age> "{i}" .' for i in range(1, 11)))
    text = "{ q(func: gt(age, 8), orderasc: age) { age } }"
    refused(lambda: query(text), "not indexed")
    alter("age: int @index(int) .")
    assert query(text)["q"] == [{"age": 9}, {"age": 10}]


def begin_write(value: str) -> dict:
    """A write that is not committed yet. Gives its transaction."""
    return mutate(f'_:a <name> "{value}" .', path="/mutate")["extensions"]["txn"]


def finish(txn: dict, extra: str = "") -> None:
    body = {"keys": txn.get("keys", []), "preds": txn.get("preds", [])}
    call(f"/commit?startTs={txn['start_ts']}{extra}", body)


NAMES = "{ q(func: has(name), orderasc: name) { name } }"


def names(path: str = "/query") -> list:
    return [row["name"] for row in query(NAMES, path)["q"]]


@probe
def acid():
    fresh("name: string @index(exact) .")
    for extra, kept in (("&abort=true", []), ("", ["one", "two"])):
        txn = begin_write("one")
        more = mutate('_:b <name> "two" .', path=f"/mutate?startTs={txn['start_ts']}")
        for part in ("keys", "preds"):
            txn[part] = txn.get(part, []) + more["extensions"]["txn"].get(part, [])
        assert names() == []
        finish(txn, extra)
        assert names() == kept
    # By default a commit is not synced to disk.
    text = inside("dgraph", "alpha", "--help")
    assert 'Most users should be OK with choosing "process". (default "process")' in text


@probe
def isolation_level():
    fresh("name: string @index(exact) .")
    mutate('_:a <name> "before" .')
    start = call("/query", NAMES)["extensions"]["txn"]["start_ts"]
    mutate('_:b <name> "later" .')
    assert names() == ["before", "later"]
    assert names(f"/query?startTs={start}") == ["before"]


@probe
def concurrent_writers():
    fresh("name: string @index(exact) .")
    first, second = begin_write("one"), begin_write("two")
    finish(first)
    finish(second)
    assert names() == ["one", "two"]


@probe
def durability_settings():
    with another("--survive filesystem") as (_, port):
        ready(port)
    run = ["docker", "run", "--rm", IMAGE, "dgraph", "alpha", "--survive", "sometimes"]
    done = subprocess.run(run, capture_output=True, text=True, timeout=120)
    assert done.returncode != 0 and "Invalid survival mode" in done.stdout + done.stderr


@probe
def on_disk():
    with another() as (name, port):
        ready(port)
        wait_until(lambda: not alter("name: string @index(exact) .", port=port), 60)
        mutate('_:a <name> "kept" .', port=port)
        subprocess.run(["docker", "restart", name], check=True, capture_output=True)
        port = published(name)
        ready(port)
        wait_until(lambda: query(NAMES, port=port)["q"] == [{"name": "kept"}], 60)


@probe
def server():
    assert call("/health")[0]["version"] == f"v{VERSION}"


@probe
def container_image():
    assert call("/health")[0]["instance"] == "alpha"  # every probe here runs in the image


@probe
def http_api():
    fresh("name: string @index(exact) .")
    mutate('_:a <name> "answer" .')
    assert names() == ["answer"]


@probe
def bolt():
    # Neither the HTTP nor the gRPC port answers the Bolt greeting.
    greeting = bytes.fromhex("6060b017") + bytes(3) + b"\x04" + bytes(12)
    with container(IMAGE, 8080, "-p", "127.0.0.1::9080", command=("sh", "-c", START)) as (
        name,
        port,
    ):
        ready(port)
        listing = ["docker", "port", name, "9080"]
        grpc = subprocess.run(listing, check=True, capture_output=True, text=True).stdout
        for target in (port, int(grpc.split()[0].rsplit(":", 1)[1])):
            with socket.create_connection(("127.0.0.1", target), timeout=10) as client:
                client.sendall(greeting)
                try:
                    answer = client.recv(4)
                except (ConnectionError, TimeoutError):
                    answer = b""
            # A Bolt server answers with four bytes naming the version, here 4.
            assert answer != b"\x00\x00\x00\x04", "Bolt answered: update the entry"


@probe
def command_line():
    # The one command has no way to run a query.
    listed = inside("dgraph", "--help")
    commands = re.findall(r"^  ([a-z_]+) ", listed, re.MULTILINE)
    assert "live" in commands and not {"query", "shell", "console"} & set(commands)
    for word in ("query", "shell", "console"):
        refused(lambda name=word: inside("dgraph", name), "unknown command")


@probe
def bulk_import():
    fresh("name: string @index(exact) .")
    inside("sh", "-c", "seq 5000 | sed 's/.*/_:n& <name> \"n&\" ./' | gzip > /tmp/many.rdf.gz")
    inside("sh", "-c", "cd /tmp && dgraph live -f many.rdf.gz")
    assert query("{ q(func: has(name)) { count(uid) } }")["q"] == [{"count": 5000}]


@probe
def export():
    fresh("name: string .", "knows: [uid] .")
    mutate('_:a <name> "Ada" .', '_:b <name> "Bo" .', "_:a <knows> _:b (since=2020) .")
    admin('mutation { export(input: {format: "rdf"}) { response { code } } }')
    read = "cat /dgraph/export/*/*.rdf.gz | zcat"
    wait_until(lambda: "since=2020" in inside("sh", "-c", read))
    text = inside("sh", "-c", read)
    assert '"Ada"' in text and '"Bo"' in text and "<knows>" in text


@probe
def metrics():
    url = f"http://127.0.0.1:{server_port}/debug/prometheus_metrics"
    assert "# TYPE dgraph_" in urllib.request.urlopen(url, timeout=10).read().decode()


@probe
def slow_query_log():
    fresh("name: string .")
    text = "{ slow_marker(func: has(name)) { name } }"
    query(text)
    logs = ["docker", "logs", server_id]

    def logged() -> bool:
        done = subprocess.run(logs, capture_output=True, text=True, check=True)
        lines = (done.stdout + done.stderr).splitlines()
        return any("slow operation" in line and "slow_marker" in line for line in lines)

    wait_until(logged)


@probe
def change_stream():
    fresh("name: string .")
    mutate('_:a <name> "captured" .')
    wait_until(lambda: '"value":"captured"' in inside("sh", "-c", "cat /tmp/cdc/sink.log"))


def login(user: str, password: str, port: int) -> str:
    text = f'mutation {{ login(userId: "{user}", password: "{password}")'
    return admin(text + " { response { accessJWT } } }", port=port)["login"]["response"][
        "accessJWT"
    ]


@contextmanager
def secured(*flags: str):
    """A server with access control. Gives the container and port, signed in as groot."""
    global token
    with another('--acl "secret-file=/tmp/acl"', *flags) as (name, port):
        ready(port)
        answer = []
        wait_until(lambda: answer.append(login("groot", "password", port)) or True, 60)
        token = answer[-1]
        try:
            yield name, port
        finally:
            token = None


@probe
def authentication():
    global token
    with secured() as (_, port):
        token = None
        refused(lambda: query("schema {}", port=port), "no accessJwt")
        refused(lambda: login("groot", "wrong-password", port), "invalid username or password")


@probe
def role_based_access():
    global token
    with secured() as (_, port):
        alter("name: string @index(exact) .\nsecret: string .", port=port)
        mutate('_:a <name> "Ada" .', '_:a <secret> "s" .', port=port)
        rules = 'rules: [{predicate: "name", permission: 4}]'
        admin(
            f'mutation {{ addGroup(input: [{{name: "readers", {rules}}}])'
            " { group { name } } }",
            port=port,
        )
        user = '{name: "alice", password: "alicepass", groups: [{name: "readers"}]}'
        admin(f"mutation {{ addUser(input: [{user}]) {{ user {{ name }} }} }}", port=port)
        token = login("alice", "alicepass", port)
        text = "{ q(func: has(name)) { name secret } }"
        # The new rules reach the server's cache after a moment. Read only: the secret is hidden.
        wait_until(lambda: query(text, port=port)["q"] == [{"name": "Ada"}])
        refused(lambda: mutate('_:b <name> "Bo" .', port=port), "unauthorized to mutate")


@probe
def audit_log():
    with secured('--audit "output=/tmp/audit"') as (name, port):
        alter("audited: string .", port=port)

        def logged() -> bool:
            lines = inside("sh", "-c", "cat /tmp/audit/*.log", name=name).splitlines()
            entries = [json.loads(line) for line in lines]
            return any(
                entry.get("user") == "groot" and "audited: string" in entry.get("req_body", "")
                for entry in entries
            )

        wait_until(logged)


FLAGS = (
    '--feature-flags "log-slow-query-threshold=1ns"',
    '--cdc "file=/tmp/cdc"',
)

if __name__ == "__main__":
    command = ("sh", "-c", " ".join([START, *FLAGS]))
    with container(IMAGE, 8080, command=command) as (server_id, server_port):
        ready()
        wait_until(lambda: not fresh(), 60)
        main("Dgraph", VERSION)
