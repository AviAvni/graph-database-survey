# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Confirms HugeGraph features by running them. Needs Docker: uv run probes/probe_hugegraph.py"""

import base64
import gzip
import itertools
import json
import socket
import ssl
import subprocess
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile
from contextlib import contextmanager
from functools import cache, partial
from pathlib import Path

from common import PLAIN_TEXT, container, download, main, probe, refused, wait_until

VERSION = "1.7.0"
IMAGE = (
    f"hugegraph/hugegraph:{VERSION}"
    "@sha256:077b89e1f2d5e228d99598bdb537161fb2e8a7b5abedf4724d97cf4de11529ba"
)
TOOLCHAIN = f"apache-hugegraph-toolchain-incubating-{VERSION}"
TOOLCHAIN_URL = f"https://archive.apache.org/dist/hugegraph/{VERSION}/{TOOLCHAIN}.tar.gz"
TOOLCHAIN_SHA256 = "a86e1dea8d5190f0f1b41356413602bdb4be607281db8e6ab96100bec2af4dba"
GRAPH = "/graphspaces/DEFAULT/graphs/hugegraph"
ADMIN = "admin:secret123"
# Log queries slower than 1 ms, so that the slow query log can be seen to work.
SLOW = (
    "sed -i 's/^log.slow_query_threshold=.*/log.slow_query_threshold=1/'"
    " conf/rest-server.properties"
)
names = (f"p{i}" for i in itertools.count())
main_name = auth_name = ""
main_port = auth_port = 0


def docker(*arguments: str) -> str:
    command = ["docker", *arguments]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


def call(path: str, body=None, port: int = 0, login: str = "admin:admin", tls=None):
    """One REST request. A dict body is sent as JSON, a string as it is."""
    scheme = "https" if tls else "http"
    headers = {"Content-Type": "application/json"}
    if login:
        headers["Authorization"] = f"Basic {base64.b64encode(login.encode()).decode()}"
    data = None
    if body is not None:
        data = (body if isinstance(body, str) else json.dumps(body)).encode()
    url = f"{scheme}://127.0.0.1:{port or main_port}{path}"
    request = urllib.request.Request(url, data, headers)

    def read(reply) -> str:
        raw = reply.read()
        return (gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw).decode()

    try:
        with urllib.request.urlopen(request, timeout=60, context=tls) as reply:
            text = read(reply)
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"{error.code} {read(error)}") from None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def cypher(query: str) -> list:
    reply = call(f"{GRAPH}/cypher", query)
    if reply["status"]["code"] != 200:
        raise RuntimeError(reply["status"]["message"])
    return reply["result"]["data"]


def gremlin(script: str) -> list:
    aliases = {"graph": "DEFAULT-hugegraph", "g": "__g_DEFAULT-hugegraph"}
    return call("/gremlin", {"gremlin": script, "aliases": aliases})["result"]["data"]


def key(name: str, kind: str = "TEXT", cardinality: str = "SINGLE") -> None:
    body = {"name": name, "data_type": kind, "cardinality": cardinality}
    call(f"{GRAPH}/schema/propertykeys", body)


def vertex_label(properties: tuple[str, ...] = (), **options) -> str:
    """A new vertex label whose vertices have ids chosen by the client."""
    name = next(names)
    body = {"name": name, "properties": list(properties), "id_strategy": "CUSTOMIZE_STRING"}
    call(f"{GRAPH}/schema/vertexlabels", body | options)
    return name


def edge_label(vertex: str, properties: tuple[str, ...] = ()) -> str:
    name = next(names)
    body = {"name": name, "source_label": vertex, "target_label": vertex}
    call(f"{GRAPH}/schema/edgelabels", body | {"properties": list(properties)})
    return name


def index(label: str, field: str, kind: str) -> None:
    body = {
        "name": next(names), "base_type": "VERTEX_LABEL", "base_value": label,
        "index_type": kind, "fields": [field],
    }  # fmt: skip
    task = call(f"{GRAPH}/schema/indexlabels", body)["task_id"]
    if task:
        finished(task)


def vertex(label: str, name: str | None = None, **properties) -> dict:
    body = {"label": label, "properties": properties}
    if name:
        body["id"] = name
    return call(f"{GRAPH}/graph/vertices", body)


def edge(label: str, vertices: str, start: str, end: str, **properties) -> None:
    body = {
        "label": label, "outV": start, "inV": end, "outVLabel": vertices,
        "inVLabel": vertices, "properties": properties,
    }  # fmt: skip
    call(f"{GRAPH}/graph/edges", body)


def finished(task: int, port: int = 0) -> dict:
    found = {}

    def check() -> bool:
        found.update(call(f"{GRAPH}/tasks/{task}", port=port))
        assert found["task_status"] not in ("failed", "cancelled"), found
        return found["task_status"] == "success"

    wait_until(check, 90)
    return found


def ready(port: int, **options) -> None:
    wait_until(lambda: call("/graphs", port=port, **options)["graphs"] == ["hugegraph"], 150)


def mapped(name: str) -> int:
    return int(docker("port", name, "8080").split()[0].rsplit(":", 1)[1])


@contextmanager
def server_with(*options: str, setup: str = "", login: str = "admin:admin", tls=None):
    """A server. `setup` is a shell command run before the image's own start script."""
    command = ("bash", "-c", f"{setup} && exec ./docker-entrypoint.sh") if setup else ()
    with container(IMAGE, 8080, *options, command=command) as (name, port):
        ready(port, login=login, tls=tls)
        yield name, port


def chain() -> tuple[str, str]:
    """Four vertices: three roads in a line. Gives the vertex and edge labels."""
    label = vertex_label()
    road = edge_label(label)
    for i in "1234":
        vertex(label, label + i)
    for start, end in ("12", "23", "34"):
        edge(road, label, label + start, label + end)
    return label, road


@probe
def property_graph():
    key("pg_x", "INT")
    label = vertex_label(("pg_x",))
    road = edge_label(label, ("pg_x",))
    vertex(label, "pg1", pg_x=1)
    vertex(label, "pg2", pg_x=2)
    edge(road, label, "pg1", "pg2", pg_x=3)
    query = f"g.V('pg1').outE('{road}').as('r').inV().as('b').select('r','b').by('pg_x').by('pg_x')"
    assert gremlin(query) == [{"r": 3, "b": 2}]


@probe
def typed_schema():
    key("age", "INT")
    label = vertex_label(("age",))
    vertex(label, "ty1", age=7)
    refused(lambda: vertex(label, "ty2", age="old"), "invalid property value")
    refused(lambda: vertex(label, "ty3", undeclared=1), "undefined property key")


@probe
def constraints():
    key("uid")
    key("nick")
    label = vertex_label(("uid", "nick"), id_strategy="AUTOMATIC", nullable_keys=["nick"])
    index(label, "uid", "UNIQUE")
    vertex(label, uid="u")
    refused(lambda: vertex(label, uid="u"), "unique")
    refused(lambda: vertex(label, nick="n"), "non-null")


@probe
def nested_values():
    key("tags", "TEXT", "LIST")
    key("marks", "INT", "SET")
    label = vertex_label(("tags", "marks"))
    vertex(label, "ne1", tags=["a", "a"], marks=[1, 1])
    stored = call(f"{GRAPH}/graph/vertices/%22ne1%22")["properties"]
    assert stored == {"tags": ["a", "a"], "marks": [1]}
    refused(lambda: key("doc", "MAP"), "not one of the values accepted")


@probe
def temporal_spatial():
    key("born", "DATE")
    label = vertex_label(("born",))
    vertex(label, "te1", born="2026-12-27")
    stored = call(f"{GRAPH}/graph/vertices/%22te1%22")["properties"]
    assert stored["born"].startswith("2026-12-27")
    for kind in ("POINT", "GEOMETRY"):
        refused(lambda kind=kind: key("place", kind), "not one of the values accepted")


@probe
def opencypher():
    key("cname")
    label = next(names)
    body = {"name": label, "properties": ["cname"], "primary_keys": ["cname"]}
    call(f"{GRAPH}/schema/vertexlabels", body)
    road = edge_label(label)
    for name in ("a", "b", "c"):
        cypher(f"CREATE (:{label} {{cname: '{name}'}})")
    for start, end in ("ab", "bc"):
        cypher(
            f"MATCH (a:{label} {{cname: '{start}'}}), (b:{label} {{cname: '{end}'}})"
            f" CREATE (a)-[:{road}]->(b)"
        )
    query = f"MATCH (n:{label}) WITH n.cname AS v ORDER BY v DESC RETURN collect(v) AS all"
    assert cypher(query) == [{"all": ["c", "b", "a"]}]
    assert cypher("RETURN 1 AS x UNION RETURN 2 AS x") == [{"x": 1}, {"x": 2}]
    for _ in range(2):
        cypher(f"MERGE (n:{label} {{cname: 'a'}}) RETURN n.cname")
    assert cypher(f"MATCH (n:{label}) RETURN count(n) AS n") == [{"n": 3}]
    # Only a subset: a shortestPath pattern is not translated.
    refused(
        lambda: cypher(f"MATCH p = shortestPath((a:{label})-[*]->(b:{label})) RETURN p"),
        "unsupported match pattern",
    )


@probe
def variable_length_paths():
    label, road = chain()
    query = f"g.V('{label}1').repeat(out('{road}')).times(3).emit().id().order()"
    assert gremlin(query) == [f"{label}2", f"{label}3", f"{label}4"]
    # Cypher finds vertices by property, so it gets its own chain.
    key("vname")
    named = next(names)
    body = {"name": named, "properties": ["vname"], "primary_keys": ["vname"]}
    call(f"{GRAPH}/schema/vertexlabels", body)
    step = edge_label(named)
    for name in "abc":
        cypher(f"CREATE (:{named} {{vname: '{name}'}})")
    for start, end in ("ab", "bc"):
        cypher(
            f"MATCH (a:{named} {{vname: '{start}'}}), (b:{named} {{vname: '{end}'}})"
            f" CREATE (a)-[:{step}]->(b)"
        )
    query = f"MATCH (:{named} {{vname: 'a'}})-[:{step}*1..2]->(b) RETURN b.vname AS v ORDER BY v"
    assert cypher(query) == [{"v": "b"}, {"v": "c"}]
    path = f"{GRAPH}/traversers/kout?source=%22{label}1%22&max_depth=2&nearest=false"
    assert call(path + "&direction=OUT")["vertices"] == [f"{label}3"]


@probe
def shortest_paths():
    key("km", "INT")
    label = vertex_label()
    road = edge_label(label, ("km",))
    for name in ("sp1", "sp2", "sp3"):
        vertex(label, name)
    # The direct road is longer than the detour.
    edge(road, label, "sp1", "sp2", km=10)
    edge(road, label, "sp1", "sp3", km=1)
    edge(road, label, "sp3", "sp2", km=1)
    ends = "source=%22sp1%22&target=%22sp2%22&direction=OUT&max_depth=5"
    assert call(f"{GRAPH}/traversers/shortestpath?{ends}")["path"] == ["sp1", "sp2"]
    ends = "source=%22sp1%22&target=%22sp2%22&direction=OUT&weight=km&with_vertex=false"
    found = call(f"{GRAPH}/traversers/weightedshortestpath?{ends}")["path"]
    assert found["vertices"] == ["sp1", "sp3", "sp2"] and found["weight"] == 2, found


@probe
def graph_algorithms():
    # Its own server: page_rank writes its result on every vertex, and it fails if the graph
    # also holds a vertex label with other declared properties.
    with server_with() as (_, port):
        send = partial(call, port=port)
        send(f"{GRAPH}/schema/vertexlabels", {"name": "v", "id_strategy": "CUSTOMIZE_STRING"})
        edge_schema = {"name": "e", "source_label": "v", "target_label": "v"}
        send(f"{GRAPH}/schema/edgelabels", edge_schema)
        for name in "1234":
            send(f"{GRAPH}/graph/vertices", {"label": "v", "id": name, "properties": {}})
        for start, end in ("12", "23", "34"):
            body = {
                "label": "e", "outV": start, "inV": end, "outVLabel": "v", "inVLabel": "v",
                "properties": {},
            }  # fmt: skip
            send(f"{GRAPH}/graph/edges", body)

        def job(name: str) -> dict:
            task = send(f"{GRAPH}/jobs/algorithm/{name}", {})["task_id"]
            return json.loads(finished(task, port)["task_result"])

        degrees = job("degree_centrality")
        assert [degrees[name] for name in "1234"] == [1, 2, 2, 1], degrees
        assert job("lpa")["communities"] >= 1
        assert job("louvain")
        assert job("page_rank")["iteration_times"] > 0
        stored = send(f"{GRAPH}/graph/vertices/%224%22")["properties"]
        assert stored["r_rank"] > 0 and "c_label" in stored, stored


@probe
def vector_index():
    label = vertex_label()
    refused(lambda: index(label, "none", "VECTOR"), "not one of the values accepted")


@probe
def full_text_index():
    key("text")
    label = vertex_label(("text",))
    index(label, "text", "SEARCH")
    vertex(label, "ft1", text="a long text that mentions a graph once among many other words")
    vertex(label, "ft2", text="graph databases store a graph")
    vertex(label, "ft3", text="cooking")
    query = f"g.V().has('{label}', 'text', Text.contains('database graph'))"
    found = gremlin(query)
    # Words are matched in any order, and no score comes back with the matches.
    assert sorted(v["id"] for v in found) == ["ft1", "ft2"], found
    assert all(set(v) <= {"id", "label", "type", "properties"} for v in found), found
    assert all(set(v["properties"]) == {"text"} for v in found), found


@probe
def property_indexes():
    key("num", "INT")
    label = vertex_label(("num",), enable_label_index=True)
    for i in range(20):
        vertex(label, f"ix{i}", num=i)
    query = f"g.V().has('{label}', 'num', gt(15)).count()"
    refused(lambda: gremlin(query), "index")
    index(label, "num", "RANGE")
    assert gremlin(query) == [4]


@probe
def query_plans():
    measured = gremlin("g.V().out().count().profile().next().toString()")[0]
    assert "Traversal Metrics" in measured and "HugeGraphStep" in measured, measured


@probe
def slow_query_log():
    gremlin("g.V().out().out().count()")
    cat = ("exec", main_name, "cat", "logs/slow_query.log")

    def logged() -> bool:
        lines = docker(*cat).splitlines()
        return any("[Slow Query]" in x and "path=gremlin" in x for x in lines)

    wait_until(logged)


@probe
def server():
    assert call("/versions")["versions"]["core"] == VERSION


@probe
def container_image():
    assert call("/graphs") == {"graphs": ["hugegraph"]}  # every probe here runs in the image


@probe
def http_api():
    assert gremlin("40 + 2") == [42]


@probe
def bolt():
    # The server speaks HTTP only: a Bolt greeting gets no Bolt answer.
    with socket.create_connection(("127.0.0.1", main_port), timeout=10) as client:
        client.sendall(bytes.fromhex("6060b017") + bytes(3) + b"\x04" + bytes(12))
        try:
            answer = client.recv(64)
        except (ConnectionError, TimeoutError):
            answer = b""
    assert len(answer) != 4, answer
    exposed = docker("image", "inspect", IMAGE, "--format", "{{json .Config.ExposedPorts}}")
    assert "7687" not in exposed, exposed


@probe
def metrics():
    text = call("/metrics")
    assert "# TYPE hugegraph_info" in text and "org_apache_hugegraph" in text, text[:200]


@cache
def toolchain() -> None:
    """Copies HugeGraph-Loader and HugeGraph-Tools from the released archive into the server."""
    archive = download(TOOLCHAIN_URL, TOOLCHAIN_SHA256)
    folder = Path(tempfile.mkdtemp())
    wanted = ("loader", "tools")
    prefixes = [f"{TOOLCHAIN}/apache-hugegraph-{one}-incubating-{VERSION}/" for one in wanted]
    with tarfile.open(archive) as packed:
        members = [m for m in packed if m.name.removeprefix("./").startswith(tuple(prefixes))]
        packed.extractall(folder, members=members, filter="data")
    archive.unlink()
    for one, prefix in zip(wanted, prefixes, strict=True):
        docker("cp", str(folder / prefix), f"{main_name}:/tmp/{one}")


def inside(script: str) -> str:
    return docker("exec", "-u", "0", main_name, "bash", "-c", script)


def tool(arguments: str) -> str:
    base = "cd /tmp/tools && bash bin/hugegraph --url http://127.0.0.1:8080 --graph hugegraph "
    return inside(base + arguments)


@probe
def command_line():
    toolchain()
    answer = tool("""gremlin-execute --script 'println("x"); 6 * 7'""")
    assert "42" in answer, answer


@probe
def bulk_import():
    toolchain()
    files = {
        "p.csv": "lname,age\nzed,3\nyan,4\n",
        "schema.groovy": (
            'schema.propertyKey("lname").asText().ifNotExist().create();\n'
            'schema.propertyKey("age").asInt().ifNotExist().create();\n'
            'schema.vertexLabel("loaded").properties("lname", "age")'
            '.primaryKeys("lname").ifNotExist().create();\n'
        ),
        "struct.json": json.dumps(
            {
                "version": "2.0",
                "structs": [
                    {
                        "id": "1",
                        "input": {"type": "FILE", "path": "/tmp/imp/p.csv", "format": "CSV"},
                        "vertices": [{"label": "loaded"}],
                        "edges": [],
                    }
                ],
            }
        ),
    }
    folder = Path(tempfile.mkdtemp()) / "imp"
    folder.mkdir()
    for name, content in files.items():
        (folder / name).write_text(content)
    docker("cp", str(folder), f"{main_name}:/tmp/imp")
    inside(
        "cd /tmp/loader && bash bin/hugegraph-loader.sh -g hugegraph -f /tmp/imp/struct.json"
        " -s /tmp/imp/schema.groovy -h 127.0.0.1 -p 8080"
    )
    assert gremlin("g.V().hasLabel('loaded').values('age').order()") == [3, 4]


@probe
def export():
    toolchain()
    key("exp")
    label = vertex_label(("exp",))
    vertex(label, "exported-vertex", exp="exported-value")
    tool("backup -t vertex -d /tmp/backup")
    folder = Path(tempfile.mkdtemp())
    docker("cp", f"{main_name}:/tmp/backup/.", str(folder))
    text = ""
    for path in folder.glob("*.zip"):
        with zipfile.ZipFile(path) as packed:
            text += "".join(packed.read(n).decode() for n in packed.namelist())
    assert '"exported-vertex"' in text and '"exported-value"' in text, text[:300]


@probe
def on_disk():
    with server_with() as (name, port):
        schema = {"name": "kept", "id_strategy": "CUSTOMIZE_STRING"}
        call(f"{GRAPH}/schema/vertexlabels", schema, port=port)
        body = {"label": "kept", "id": "k", "properties": {}}
        call(f"{GRAPH}/graph/vertices", body, port=port)
        assert docker("exec", name, "bash", "-c", "find rocksdb-data -type f | head -1")
        docker("restart", name)
        port = mapped(name)
        ready(port)
        assert call(f"{GRAPH}/graph/vertices/%22k%22", port=port)["label"] == "kept"


@probe
def in_memory():
    # The memory backend needs the text serializer; the image is set up for RocksDB.
    setup = (
        "sed -i 's/^backend=.*/backend=memory/; s/^serializer=.*/serializer=text/'"
        " conf/graphs/hugegraph.properties"
    )
    with server_with(setup=setup) as (name, port):
        schema = {"name": "gone", "id_strategy": "CUSTOMIZE_STRING"}
        call(f"{GRAPH}/schema/vertexlabels", schema, port=port)
        body = {"label": "gone", "id": "g", "properties": {}}
        call(f"{GRAPH}/graph/vertices", body, port=port)
        assert len(call(f"{GRAPH}/graph/vertices", port=port)["vertices"]) == 1
        assert docker("exec", name, "bash", "-c", "ls -d rocksdb* 2>/dev/null || true") == ""
        docker("restart", name)
        port = mapped(name)
        ready(port)
        assert call(f"{GRAPH}/graph/vertices", port=port)["vertices"] == []


@probe
def authentication():
    assert call(f"{GRAPH}/schema", port=auth_port, login=ADMIN)["vertexlabels"] == []
    refused(lambda: call(f"{GRAPH}/schema", port=auth_port, login=""), "credentials are required")
    wrong = "admin:wrong-password"
    refused(lambda: call(f"{GRAPH}/schema", port=auth_port, login=wrong), "failed")


@probe
def role_based_access():
    space = "/graphspaces/DEFAULT/auth"

    def admin(path: str, body: dict) -> str:
        return call(path, body, port=auth_port, login=ADMIN)["id"]

    user = admin(f"{space}/users", {"user_name": "reader", "user_password": "readerpw1"})
    group = admin("/auth/groups", {"group_name": "readers"})
    target = admin(
        f"{space}/targets",
        {
            "target_name": "all", "target_graph": "hugegraph", "target_url": "127.0.0.1:8080",
            "target_resources": [{"type": "ALL"}],
        },
    )  # fmt: skip
    access = {"group": group, "target": target, "access_permission": "READ"}
    admin(f"{space}/accesses", access)
    admin(f"{space}/belongs", {"user": user, "group": group})

    def reader(body: dict | None = None) -> dict:
        path = f"{GRAPH}/schema/propertykeys"
        return call(path, body, port=auth_port, login="reader:readerpw1")

    assert reader() == {"propertykeys": []}
    refused(lambda: reader({"name": "x", "data_type": "TEXT"}), "permission denied: write")


@probe
def audit_log():
    call(f"{GRAPH}/schema/vertexlabels", port=auth_port, login=ADMIN)
    cat = ("exec", auth_name, "bash", "-c", "cat logs/audit-*.log")
    wait_until(lambda: "User 'admin' is allowed to read" in docker(*cat))


@probe
def encryption_in_transit():
    setup = (
        "keytool -genkeypair -keystore conf/probe.jks -storepass changeit -keypass changeit"
        " -alias probe -keyalg RSA -dname CN=127.0.0.1 -ext SAN=ip:127.0.0.1"
        " && sed -i 's|^restserver.url=.*|restserver.url=https://0.0.0.0:8080|'"
        " conf/rest-server.properties"
        " && printf '\\nssl.server_keystore_file=conf/probe.jks\\n"
        "ssl.server_keystore_password=changeit\\n' >> conf/rest-server.properties"
    )
    tls = ssl._create_unverified_context()  # the certificate is made for this run
    with server_with(setup=setup, tls=tls) as (_, port):
        assert call("/versions", port=port, tls=tls)["versions"]["core"] == VERSION
        refused(lambda: plain_request(port), *PLAIN_TEXT)


def plain_request(port: int) -> None:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/versions", timeout=10) as reply:
        reply.read()


if __name__ == "__main__":
    with server_with(setup=SLOW) as (main_name, main_port):
        with server_with("-e", "PASSWORD=secret123", login=ADMIN) as (auth_name, auth_port):
            main("HugeGraph", VERSION)
