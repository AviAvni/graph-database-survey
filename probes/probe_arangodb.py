# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Confirms ArangoDB features by running them. Needs Docker: uv run probes/probe_arangodb.py"""

import base64
import itertools
import json
import socket
import subprocess
import urllib.request
from urllib.error import HTTPError

from common import container, main, probe, refused, wait_until

VERSION = "4.0.0"
IMAGE = f"arangodb/core:{VERSION}"
TOOLS = f"arangodb/client-tools:{VERSION}"
PASSWORD = ("-e", "ARANGO_ROOT_PASSWORD=secret")
names = (f"probe{i}" for i in itertools.count())
server_id: str
server_port: int


def call(
    path: str, body=None, method=None, user="root", password="secret", headers=None, port=None
):
    """One request to the HTTP API. An error status raises with the server's message."""
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    request = urllib.request.Request(
        f"http://127.0.0.1:{port or server_port}{path}",
        None if body is None else json.dumps(body).encode(),
        {"Authorization": f"Basic {token}", **(headers or {})},
        method=method,
    )
    try:
        reply = urllib.request.urlopen(request, timeout=60)
        text = reply.read().decode()
    except HTTPError as error:
        raise RuntimeError(f"{error.code} {error.read().decode()}") from None
    is_json = reply.headers.get_content_type() == "application/json"
    return json.loads(text) if is_json else text


def aql(query: str, **options) -> list:
    return call("/_api/cursor", {"query": query}, **options)["result"]


def collection(*documents: str, edge: bool = False, **settings) -> str:
    """A new collection holding the documents, each written as an AQL object."""
    name = next(names)
    call("/_api/collection", {"name": name, "type": 3 if edge else 2, **settings})
    for document in documents:
        aql(f"INSERT {document} INTO {name}")
    return name


def count(name: str, **options) -> int:
    return aql(f"RETURN LENGTH({name})", **options)[0]


def chain() -> tuple[str, str]:
    """Nodes 1 to 5 linked in a row."""
    nodes = collection(*(f"{{_key: '{i}'}}" for i in range(1, 6)))
    links = [f"{{_from: '{nodes}/{i}', _to: '{nodes}/{i + 1}'}}" for i in range(1, 5)]
    return nodes, collection(*links, edge=True)


def client(script: str) -> str:
    """Runs a shell script with the client tools, on the server's network."""
    run = ["docker", "run", "--rm", "--network", f"container:{server_id}", TOOLS, "sh", "-c"]
    done = subprocess.run([*run, script], capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


@probe
def property_graph():
    nodes = collection("{_key: 'a', x: 1}", "{_key: 'b'}")
    links = collection(f"{{_from: '{nodes}/a', _to: '{nodes}/b', y: 2}}", edge=True)
    query = f"FOR v, e IN 1..1 OUTBOUND '{nodes}/a' {links} RETURN [v._key, e.y]"
    assert aql(query) == [["b", 2]]


@probe
def typed_schema():
    rule = {"properties": {"name": {"type": "string"}}}
    for edge, ends in ((False, ""), (True, "_from: 'n/1', _to: 'n/2', ")):
        name = collection(edge=edge, schema={"rule": rule, "level": "strict"})
        aql(f"INSERT {{{ends}name: 'Malmö'}} INTO {name}")
        wrong = f"INSERT {{{ends}name: 5}} INTO {name}"
        refused(lambda query=wrong: aql(query), "schema")


@probe
def constraints():
    name = collection(schema={"rule": {"required": ["id"]}, "level": "strict"})
    call(f"/_api/index?collection={name}", {"type": "persistent", "fields": ["id"], "unique": True})
    aql(f"INSERT {{id: 1}} INTO {name}")
    refused(lambda: aql(f"INSERT {{id: 1}} INTO {name}"), "unique constraint violated")
    refused(lambda: aql(f"INSERT {{x: 1}} INTO {name}"), "schema")


@probe
def nested_values():
    name = collection("{list: [1, [2, 3]], map: {x: {y: 1}}}")
    assert aql(f"FOR d IN {name} RETURN [d.list, d.map.x.y]") == [[[1, [2, 3]], 1]]


@probe
def temporal_spatial():
    # Dates are only numbers and strings: there is no date type.
    query = "LET d = DATE_ADD('2026-12-27', 5, 'days') RETURN [TYPENAME(d), TYPENAME(DATE_NOW())]"
    assert aql(query) == [["string", "number"]]
    name = collection("{p: GEO_POINT(34, 32)}")
    call(f"/_api/index?collection={name}", {"type": "geo", "fields": ["p"], "geoJson": True})
    meters = aql(f"FOR d IN {name} RETURN GEO_DISTANCE(d.p, GEO_POINT(34, 33))")[0]
    assert 110_000 < meters < 112_500


@probe
def variable_length_paths():
    nodes, links = chain()
    query = f"FOR v IN 1..3 OUTBOUND '{nodes}/1' {links} RETURN v._key"
    assert aql(query) == ["2", "3", "4"]


@probe
def shortest_paths():
    nodes, links = chain()
    query = f"FOR v IN OUTBOUND SHORTEST_PATH '{nodes}/1' TO '{nodes}/5' {links} RETURN v._key"
    assert aql(query) == ["1", "2", "3", "4", "5"]
    # The direct road is longer than the detour.
    roads = (("1", "2", 10), ("1", "3", 1), ("3", "2", 1))
    links = collection(
        *(f"{{_from: '{nodes}/{a}', _to: '{nodes}/{b}', km: {km}}}" for a, b, km in roads),
        edge=True,
    )
    query = (
        f"FOR v IN OUTBOUND SHORTEST_PATH '{nodes}/1' TO '{nodes}/2' {links}"
        " OPTIONS {weightAttribute: 'km'} RETURN v._key"
    )
    assert aql(query) == ["1", "3", "2"]


@probe
def user_functions():
    body = {"name": "probe::twice", "code": "function (x) { return x * 2; }"}
    refused(lambda: call("/_api/aqlfunction", body), "404")
    refused(lambda: aql("RETURN probe::twice(21)"), "not possible in this build")


@probe
def graph_algorithms():
    # The server has neither an AQL function nor the old Pregel API for them.
    refused(lambda: aql("RETURN PAGERANK('v', 'e')"), "unknown function")
    body = {"algorithm": "pagerank", "graphName": "g"}
    refused(lambda: call("/_api/control_pregel", body), "404")


def vector_collection() -> str:
    name = collection()
    aql(f"FOR i IN 1..100 INSERT {{_key: TO_STRING(i), id: i, v: [i, 0]}} INTO {name}")
    params = {"metric": "l2", "dimension": 2, "nLists": 2}
    index = {"type": "vector", "fields": ["v"], "params": params}
    call(f"/_api/index?collection={name}", index)
    return name


@probe
def vector_index():
    name = vector_collection()
    query = f"FOR d IN {name} SORT APPROX_NEAR_L2(d.v, [2.9, 0], {{nProbe: 2}}) LIMIT 2 RETURN d.id"
    assert aql(query) == [3, 2]
    plan = call("/_api/explain", {"query": query})["plan"]["nodes"]
    assert "EnumerateNearVectorNode" in [node["type"] for node in plan]


@probe
def graph_vector_queries():
    name = vector_collection()
    other = collection("{_key: 'x', name: 'near'}")
    links = collection(f"{{_from: '{name}/3', _to: '{other}/x'}}", edge=True)
    query = (
        f"FOR d IN {name} SORT APPROX_NEAR_L2(d.v, [3, 0], {{nProbe: 2}}) LIMIT 1"
        f" FOR x IN 1..1 OUTBOUND d {links} RETURN x.name"
    )
    assert aql(query) == ["near"]


@probe
def full_text_index():
    name = collection(
        "{id: 1, t: 'a long text that mentions a graph once among many other words'}",
        "{id: 2, t: 'graphs: graph databases store a graph'}",
        "{id: 3, t: 'cooking'}",
    )
    view = next(names)
    links = {name: {"fields": {"t": {"analyzers": ["text_en"]}}}}
    call("/_api/view", {"name": view, "type": "arangosearch", "links": links})
    query = (
        f"FOR d IN {view} SEARCH ANALYZER(d.t IN TOKENS('GRAPH', 'text_en'), 'text_en')"
        " OPTIONS {waitForSync: true} SORT BM25(d) DESC RETURN d.id"
    )
    assert aql(query) == [2, 1]


@probe
def property_indexes():
    name = collection()
    aql(f"FOR i IN 1..100 INSERT {{id: i}} INTO {name}")
    call(f"/_api/index?collection={name}", {"type": "persistent", "fields": ["id"]})
    query = f"FOR d IN {name} FILTER d.id > 90 RETURN d.id"
    plan = call("/_api/explain", {"query": query})["plan"]["nodes"]
    assert "IndexNode" in [node["type"] for node in plan]
    assert sorted(aql(query)) == list(range(91, 101))


@probe
def query_plans():
    query = f"FOR d IN {collection('{}')} RETURN d"
    plan = call("/_api/explain", {"query": query})["plan"]["nodes"]
    assert "EnumerateCollectionNode" in [node["type"] for node in plan]
    run = call("/_api/cursor", {"query": query, "options": {"profile": 2}})
    assert any(node["items"] == 1 for node in run["extra"]["stats"]["nodes"])


@probe
def slow_query_log():
    settings = {"slowQueryThreshold": 0.5, "trackSlowQueries": True}
    call("/_api/query/properties", settings, "PUT")
    query = "RETURN SLEEP(1)"
    aql(query)
    assert query in [slow["query"] for slow in call("/_api/query/slow")]


def begin(name: str) -> dict:
    """Starts a transaction over several requests. Gives the header that selects it."""
    started = call("/_api/transaction/begin", {"collections": {"write": [name]}})
    return {"x-arango-trx-id": started["result"]["id"]}


def finish(transaction: dict, method: str) -> None:
    call(f"/_api/transaction/{transaction['x-arango-trx-id']}", method=method)


@probe
def acid():
    name = collection()
    for method, kept in (("DELETE", 0), ("PUT", 2)):
        transaction = begin(name)
        aql(f"INSERT {{}} INTO {name}", headers=transaction)
        aql(f"INSERT {{}} INTO {name}", headers=transaction)
        finish(transaction, method)
        assert count(name) == kept
    # A commit is not forced to disk unless asked for.
    assert call(f"/_api/collection/{name}/properties")["waitForSync"] is False


@probe
def isolation_level():
    name = collection("{}")
    reader = begin(name)
    assert count(name, headers=reader) == 1
    aql(f"INSERT {{}} INTO {name}")
    assert count(name) == 2 and count(name, headers=reader) == 1
    finish(reader, "PUT")


@probe
def concurrent_writers():
    name = collection()
    first, second = begin(name), begin(name)
    # Both transactions have written before either one commits.
    aql(f"INSERT {{}} INTO {name}", headers=first)
    aql(f"INSERT {{}} INTO {name}", headers=second)
    finish(first, "PUT")
    finish(second, "PUT")
    assert count(name) == 2


@probe
def durability_settings():
    for sync in (True, False):
        name = collection(waitForSync=sync)
        assert call(f"/_api/collection/{name}/properties")["waitForSync"] is sync
        written = call(f"/_api/document/{name}", {})
        assert "_key" in written
    # A single write can ask for it too: 201 means on disk, 202 means accepted.
    token = base64.b64encode(b"root:secret").decode()
    for sync, status in (("true", 201), ("false", 202)):
        url = f"http://127.0.0.1:{server_port}/_api/document/{name}?waitForSync={sync}"
        request = urllib.request.Request(url, b"{}", {"Authorization": f"Basic {token}"})
        assert urllib.request.urlopen(request, timeout=10).status == status


@probe
def change_stream():
    name = collection()
    last = call("/_api/wal/lastTick")["tick"]
    aql(f"INSERT {{_key: 'seen'}} INTO {name}")
    wait_until(lambda: '"_key":"seen"' in call(f"/_api/wal/tail?from={last}"))


@probe
def on_disk():
    with container(IMAGE, 8529, *PASSWORD) as (server_name, port):
        wait_until(lambda: call("/_api/version", port=port), 60)
        call("/_api/collection", {"name": "kept"}, port=port)
        aql("INSERT {x: 1} INTO kept OPTIONS {waitForSync: true}", port=port)
        subprocess.run(["docker", "restart", server_name], check=True, capture_output=True)
        listing = ["docker", "port", server_name, "8529"]
        address = subprocess.run(listing, check=True, capture_output=True, text=True).stdout
        port = int(address.split()[0].rsplit(":", 1)[1])
        wait_until(lambda: call("/_api/version", port=port), 60)
        assert aql("FOR d IN kept RETURN d.x", port=port) == [1]


def answers_bolt(port: int) -> bool:
    """Whether the port answers the Bolt greeting for version 4."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        client.sendall(bytes.fromhex("6060b017") + bytes(3) + b"\x04" + bytes(12))
        try:
            return client.recv(4) == b"\x00\x00\x00\x04"
        except (ConnectionError, TimeoutError):
            return False


@probe
def bolt():
    assert not answers_bolt(server_port), "Bolt answered: update the entry"


@probe
def rdf():
    # The one query language does not read SPARQL, and there is no SPARQL endpoint.
    sparql = "SELECT ?s WHERE { ?s ?p ?o }"
    refused(lambda: aql(sparql), "syntax error")
    refused(lambda: call("/_api/sparql", {"query": sparql}), "404")


@probe
def opencypher():
    refused(lambda: aql("CREATE (:A {x: 1})"), "syntax error")
    # MATCH is a clause of AQL itself, and only on request.
    refused(lambda: aql("MATCH (n) RETURN n"), "experimental feature")


@probe
def in_memory():
    # The only storage engine keeps its data in files.
    assert call("/_api/engine")["name"] == "rocksdb"
    listing = ["docker", "exec", server_id, "find", "/var/lib/arangodb4", "-name", "*.log"]
    done = subprocess.run(listing, check=True, capture_output=True, text=True)
    assert "engine-rocksdb" in done.stdout, done.stdout


@probe
def server():
    assert call("/_api/version")["version"] == VERSION


@probe
def container_image():
    assert call("/_api/version")["server"] == "arango"  # every probe here runs in the image


@probe
def http_api():
    assert aql("RETURN 40 + 2") == [42]


@probe
def command_line():
    script = "arangosh --server.password secret --javascript.execute-string"
    assert "42" in client(f"{script} 'print(db._query(\"RETURN 40 + 2\").toArray())'")


@probe
def bulk_import():
    name = next(names)
    output = client(
        "printf 'name,age\\nAda,36\\nBo,41\\n' > /tmp/people.csv &&"
        " arangoimport --server.password secret --file /tmp/people.csv --type csv"
        f" --collection {name} --create-collection true"
    )
    assert aql(f"FOR d IN {name} SORT d.age RETURN [d.name, d.age]") == [["Ada", 36], ["Bo", 41]], (
        output
    )


@probe
def export():
    nodes, links = chain()
    graph = next(names)
    definition = {"collection": links, "from": [nodes], "to": [nodes]}
    call("/_api/gharial", {"name": graph, "edgeDefinitions": [definition]})
    base = "arangoexport --server.password secret --overwrite true"
    text = client(
        f"{base} --type xgmml --graph-name {graph} --output-directory /tmp/x >&2 &&"
        f" {base} --type jsonl --collection {links} --output-directory /tmp/j >&2 &&"
        f" cat /tmp/x/{graph}.xgmml /tmp/j/{links}.jsonl"
    )
    assert text.count("<node ") == 5 and text.count("<edge ") == 4
    assert f'"_to":"{nodes}/5"' in text


@probe
def metrics():
    text = call("/_admin/metrics/v2")
    assert "# TYPE arangodb_" in text


@probe
def authentication():
    refused(lambda: call("/_api/version", password="wrong"), "401")


@probe
def role_based_access():
    allowed, hidden = collection("{}"), collection("{}")
    call("/_api/user", {"user": "reader", "passwd": "pw"})
    call("/_api/user/reader/database/_system", {"grant": "ro"}, "PUT")
    call(f"/_api/user/reader/database/_system/{hidden}", {"grant": "none"}, "PUT")
    reader = {"user": "reader", "password": "pw"}
    assert count(allowed, **reader) == 1
    refused(lambda: aql(f"INSERT {{}} INTO {allowed}", **reader), "only level 'ro'")
    refused(lambda: aql(f"FOR d IN {hidden} RETURN d", **reader), "forbidden")


if __name__ == "__main__":
    with container(IMAGE, 8529, *PASSWORD) as (server_id, server_port):
        wait_until(lambda: call("/_api/version"), 60)
        main("ArangoDB", VERSION)
