# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Confirms JanusGraph features by running them. Needs Docker: uv run probes/probe_janusgraph.py"""

import base64
import itertools
import json
import subprocess
import urllib.error
import urllib.request
from contextlib import contextmanager

from common import container, main, probe, refused, wait_until

VERSION = "1.2.0"
IMAGE = (
    f"janusgraph/janusgraph:{VERSION}"
    "@sha256:de20eecf766f639ed31c5c3d6c18e0f82669b83d9ec91f477935643eb7ea2b65"
)
# A small heap. BerkeleyDB JE otherwise refuses writes when less than 5 GB of disk is free.
OPTIONS = (
    "-e", "JAVA_OPTIONS=-Xms256m -Xmx768m",
    "-e", "janusgraph.storage.berkeleyje.ext.je.freeDisk=0",
    "-e", "gremlinserver.channelizer=org.apache.tinkerpop.gremlin.server.channel."
    "WsAndHttpChannelizer",
)  # fmt: skip
names = (f"p{i}" for i in itertools.count())
main_name = ""
main_port = 0


def docker(*arguments: str) -> str:
    command = ["docker", *arguments]
    done = subprocess.run(command, check=True, capture_output=True, text=True)
    return done.stdout + done.stderr


def plain(value):
    """Turns typed GraphSON into Python values."""
    if isinstance(value, list):
        return [plain(one) for one in value]
    if not isinstance(value, dict):
        return value
    if "@type" not in value:
        return {key: plain(one) for key, one in value.items()}
    kind, inner = value["@type"], value["@value"]
    if kind == "g:Map":
        return {plain(k): plain(v) for k, v in zip(inner[::2], inner[1::2], strict=True)}
    return plain(inner)


def run(script: str, port: int | None = None, login: str = "") -> list:
    """Sends a Gremlin (Groovy) script to JanusGraph Server over HTTP."""
    headers = {"Content-Type": "application/json"}
    if login:
        headers["Authorization"] = f"Basic {base64.b64encode(login.encode()).decode()}"
    body = json.dumps({"gremlin": script}).encode()
    request = urllib.request.Request(f"http://127.0.0.1:{port or main_port}/", body, headers)
    try:
        with urllib.request.urlopen(request, timeout=60) as reply:
            return plain(json.loads(reply.read())["result"]["data"])
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"{error.code} {error.read().decode()}") from None


def mapped(name: str) -> int:
    return int(docker("port", name, "8182").split()[0].rsplit(":", 1)[1])


@contextmanager
def server_with(*options: str, login: str = "", command: tuple[str, ...] = ()):
    with container(IMAGE, 8182, *OPTIONS, *options, command=command) as (name, port):
        wait_until(lambda: run("1", port, login) == [1], 300)
        yield name, port


def schema(body: str) -> None:
    run(f"graph.tx().rollback(); m = graph.openManagement(); {body}; m.commit(); 1")


def chain() -> str:
    """Five vertices in a line, numbered 1 to 5. Gives their label."""
    label = next(names)
    run(
        f"v = (1..5).collect {{ g.addV('{label}').property('n_{label}', it).next() }};"
        " (0..3).each { g.addE('next').from(v[it]).to(v[it + 1]).iterate() }; 1"
    )
    return label


@probe
def property_graph():
    query = (
        "g.addV('A').property('x', 1).as('a').addV('B').addE('R').from('a')"
        ".property('y', 2).iterate();"
        " g.V().hasLabel('A').as('a').outE('R').as('r').inV().hasLabel('B')"
        ".select('a', 'r').by('x').by('y')"
    )
    assert run(query) == [{"a": 1, "r": 2}]


@probe
def typed_schema():
    schema("m.makePropertyKey('age').dataType(Integer.class).make()")
    run("g.addV('P').property('age', 7).iterate()")
    refused(
        lambda: run("g.addV('P').property('age', 'old').iterate()"),
        "not an instance of the expected data type",
    )


@probe
def constraints():
    schema(
        "k = m.makePropertyKey('uid').dataType(Integer.class).make();"
        " m.buildIndex('byUid', Vertex.class).addKey(k).unique().buildCompositeIndex();"
        " boss = m.makeEdgeLabel('boss').multiplicity(org.janusgraph.core.Multiplicity.MANY2ONE)"
        ".make()"
    )
    run("g.addV().property('uid', 1).iterate()")
    refused(lambda: run("g.addV().property('uid', 1).iterate()"), "unique")
    # A second rule: one vertex can have only one outgoing edge of this label.
    two = (
        "a = g.addV().next(); b = g.addV().next(); c = g.addV().next();"
        " g.addE('boss').from(a).to(b).iterate(); g.addE('boss').from(a).to(c).iterate()"
    )
    refused(lambda: run(two), "out-unique")


@probe
def nested_values():
    jackson = "org.apache.tinkerpop.shaded.jackson.databind"
    schema(
        "m.makePropertyKey('tags').dataType(String.class)"
        ".cardinality(org.janusgraph.core.Cardinality.LIST).make();"
        f" m.makePropertyKey('doc').dataType({jackson}.node.ObjectNode.class).make()"
    )
    run(
        f"doc = new {jackson}.ObjectMapper().readTree("
        """'{"a": {"b": [1, "x"]}}');"""
        " g.addV('L').property('tags', 'a').property('tags', 'b').property('doc', doc).iterate()"
    )
    assert run("g.V().hasLabel('L').values('tags').fold()") == [["a", "b"]]
    stored = run("g.V().hasLabel('L').values('doc').next().toString()")
    assert json.loads(stored[0]) == {"a": {"b": [1, "x"]}}


@probe
def temporal_spatial():
    schema(
        "m.makePropertyKey('born').dataType(Date.class).make();"
        " m.makePropertyKey('place').dataType(org.janusgraph.core.attribute.Geoshape.class).make()"
    )
    run(
        "g.addV('T').property('born', new Date(86400000L))"
        ".property('place', org.janusgraph.core.attribute.Geoshape.point(32, 34)).iterate()"
    )
    near = (
        "g.V().hasLabel('T').has('born', lt(new Date(172800000L))).has('place',"
        " org.janusgraph.core.attribute.Geo.geoWithin("
        "org.janusgraph.core.attribute.Geoshape.circle(33, 34, KM))).count()"
    )
    assert run(near.replace("KM", "120")) == [1]
    assert run(near.replace("KM", "100")) == [0]


@probe
def variable_length_paths():
    label = chain()
    query = (
        f"g.V().hasLabel('{label}').has('n_{label}', 1).repeat(out('next')).times(3).emit()"
        f".values('n_{label}').order()"
    )
    assert run(query) == [2, 3, 4]


def olap(script: str) -> list:
    """Runs an OLAP traversal. The compute engine saves its working data on the vertices, where a
    later traversal trips over it, so that data is removed first."""
    run("g.V().properties().filter { it.get().key().startsWith('gremlin.') }.drop().iterate(); 1")
    return run(script)


@probe
def shortest_paths():
    # The direct road is longer than the detour.
    run(
        "a = g.addV('city').property('c', 1).next(); b = g.addV('city').property('c', 2).next();"
        " c = g.addV('city').property('c', 3).next();"
        " g.addE('road').from(a).to(b).property('km', 10).iterate();"
        " g.addE('road').from(a).to(c).property('km', 1).iterate();"
        " g.addE('road').from(c).to(b).property('km', 1).iterate()"
    )
    query = (
        "g.withComputer().V().has('c', 1).shortestPath()"
        ".with(ShortestPath.target, __.has('c', 2))"
        ".with(ShortestPath.edges, __.outE('road')){weight}"
        ".toList().collect {{ p -> p.objects().findAll {{ it instanceof Vertex }}"
        ".collect {{ g.V(it).values('c').next() }} }}"
    )
    assert olap(query.format(weight="")) == [[1, 2]]
    assert olap(query.format(weight=".with(ShortestPath.distance, 'km')")) == [[1, 3, 2]]


@probe
def user_functions():
    run("def twice(x) { x * 2 }; 1")
    assert run("twice(21)") == [42]


@probe
def graph_algorithms():
    label = chain()
    start = f"g.withComputer().V().hasLabel('{label}')"
    ranks = olap(f"{start}.pageRank().with(PageRank.propertyName, 'r').values('r')")
    assert len(ranks) == 5 and len(set(ranks)) > 1
    for step, key in (("connectedComponent", "c"), ("peerPressure", "p")):
        option = "ConnectedComponent" if key == "c" else "PeerPressure"
        query = f"{start}.{step}().with({option}.propertyName, '{key}').values('{key}')"
        assert len(olap(query)) == 5


@probe
def full_text_index():
    schema(
        "k = m.makePropertyKey('text').dataType(String.class).make();"
        " m.buildIndex('words', Vertex.class).addKey(k,"
        " org.janusgraph.core.schema.Mapping.TEXT.asParameter()).buildMixedIndex('search')"
    )
    run(
        "[1: 'a long text that mentions a graph once among many other words',"
        " 2: 'graph databases store a graph', 3: 'cooking'].each { i, t ->"
        " g.addV('D').property('did', i).property('text', t).iterate() }; 1"
    )
    match = "g.V().has('text', org.janusgraph.core.attribute.Text.textContains('GRAPH'))"
    assert run(f"{match}.values('did').order()") == [1, 2]
    ranked = (
        "graph.indexQuery('words', 'v.text:graph').vertexStream()"
        ".collect(java.util.stream.Collectors.toList())"
        ".collect { [it.element.value('did'), it.score] }"
    )
    wait_until(lambda: len(run(ranked)) == 2)
    (first, high), (second, low) = run(ranked)
    assert (first, second) == (2, 1) and high > low


@probe
def property_indexes():
    schema(
        "k = m.makePropertyKey('num').dataType(Integer.class).make();"
        " m.buildIndex('byNum', Vertex.class).addKey(k).buildMixedIndex('search')"
    )
    run("(1..100).each { g.addV('N').property('num', it).iterate() }; 1")
    wait_until(lambda: run("g.V().has('num', gt(90)).count()") == [10])
    plan = run("g.V().has('num', gt(90)).profile().next().toString()")[0]
    assert "byNum" in plan, plan


@probe
def query_plans():
    plan = run("g.V().out().count().explain().toString()")[0]
    assert "Traversal Explanation" in plan and "JanusGraphStepStrategy" in plan
    measured = run("g.V().out().count().profile().next().toString()")[0]
    assert "Traversal Metrics" in measured and "time" in measured.lower()


# Another graph inside the same server, kept in memory, so that it holds only what a probe puts in.
MEMORY = "org.janusgraph.core.JanusGraphFactory.build().set('storage.backend', 'inmemory').open()"


@probe
def export():
    for kind in ("graphml", "json", "kryo"):
        path = f"/tmp/export.{kind}"
        script = (
            f"one = {MEMORY}; two = {MEMORY}; a = one.traversal(); b = two.traversal();"
            " x = a.addV('saved').property('v', 1).next(); y = a.addV('saved').next();"
            " a.addE('to').from(x).to(y).iterate(); one.tx().commit();"
            f" a.io('{path}').write().iterate();"
            f" b.io('{path}').read().iterate(); two.tx().commit();"
            " out = [b.V().hasLabel('saved').count().next(), b.E().count().next()];"
            " one.close(); two.close(); out"
        )
        assert run(script) == [2, 1], kind


@probe
def bulk_import():
    # GraphML loads through io(), but there is no CSV loader.
    graphml = (
        '<graphml><key id="labelE" for="edge" attr.name="labelE" attr.type="string"/>'
        '<graph edgedefault="directed"><node id="1"/><node id="2"/><edge source="1" target="2">'
        '<data key="labelE">to</data></edge></graph></graphml>'
    )
    docker("exec", main_name, "sh", "-c", f"echo '{graphml}' > /tmp/in.xml")
    docker("exec", main_name, "sh", "-c", "printf 'id,name\\n1,a\\n' > /tmp/in.csv")
    load = f"one = {MEMORY}; a = one.traversal(); a.io('FILE').read().iterate();"
    assert run(load.replace("FILE", "/tmp/in.xml") + " a.E().count().next()") == [1]
    refused(lambda: run(load.replace("FILE", "/tmp/in.csv") + " 1"), "could not")


@probe
def on_disk():
    with server_with() as (name, port):
        run("g.addV('kept').iterate()", port)
        docker("restart", name)
        port = mapped(name)
        wait_until(lambda: run("g.V().hasLabel('kept').count()", port) == [1], 300)


@probe
def in_memory():
    with server_with("-e", "JANUS_PROPS_TEMPLATE=inmemory") as (name, port):
        run("g.addV('gone').iterate()", port)
        assert run("g.V().count()", port) == [1]
        # No data or index files are written.
        stored = "find /var/lib/janusgraph/data /var/lib/janusgraph/index -type f 2>/dev/null"
        assert docker("exec", name, "sh", "-c", f"{stored} || true") == ""
        docker("restart", name)
        port = mapped(name)
        wait_until(lambda: run("1", port) == [1], 300)
        assert run("g.V().count()", port) == [0]


@probe
def server():
    assert run("Gremlin.version()")[0].startswith("3.")
    assert run("org.janusgraph.graphdb.configuration.JanusGraphConstants.VERSION") == [VERSION]


@probe
def container_image():
    assert run("1 + 1") == [2]  # every probe here runs in the published image


AUTH = "gremlinserver.authentication"
AUTHENTICATION = tuple(
    part
    for setting in (
        "gremlinserver.channelizer=org.apache.tinkerpop.gremlin.server.channel.HttpChannelizer",
        f"{AUTH}.authenticator="
        "org.janusgraph.graphdb.tinkerpop.gremlin.server.auth.JanusGraphSimpleAuthenticator",
        f"{AUTH}.authenticationHandler="
        "org.apache.tinkerpop.gremlin.server.handler.HttpBasicAuthenticationHandler",
        f"{AUTH}.config.defaultUsername=admin",
        f"{AUTH}.config.defaultPassword=secret",
        f"{AUTH}.config.credentialsDb=/tmp/credentials.properties",
        "gremlinserver.enableAuditLog=true",
    )
    for part in ("-e", setting)
)
# The users are kept in a second graph, which needs its own settings file.
CREDENTIALS = (
    "bash", "-c",
    "printf 'gremlin.graph=org.janusgraph.core.JanusGraphFactory\\nstorage.backend=berkeleyje\\n"
    "storage.directory=/tmp/credentials\\nstorage.berkeleyje.ext.je.freeDisk=0\\n'"
    " > /tmp/credentials.properties && exec docker-entrypoint.sh janusgraph",
)  # fmt: skip


def secured():
    return server_with(*AUTHENTICATION, login="admin:secret", command=CREDENTIALS)


@probe
def authentication():
    with secured() as (_, port):
        assert run("6 * 7", port, "admin:secret") == [42]
        refused(lambda: run("6 * 7", port), "401")
        refused(lambda: run("6 * 7", port, "admin:wrong"), "401")


@probe
def audit_log():
    with secured() as (name, port):
        run("g.V().has('audited', 1).count()", port, "admin:secret")

        def recorded() -> bool:
            lines = docker("logs", name).splitlines()
            return any("User admin with address" in x and "'audited'" in x for x in lines)

        wait_until(recorded)


@probe
def http_api():
    body = json.dumps({"gremlin": "40 + 2"}).encode()
    with urllib.request.urlopen(f"http://127.0.0.1:{main_port}/", body, timeout=20) as reply:
        data = json.loads(reply.read())["result"]["data"]["@value"]
    assert data == [{"@type": "g:Int32", "@value": 42}]


@probe
def metrics():
    options = (
        "-e", "janusgraph.metrics.enabled=true",
        "-e", "janusgraph.metrics.csv.interval=500",
        "-e", "janusgraph.metrics.csv.directory=/tmp/metrics",
    )  # fmt: skip
    with server_with(*options) as (name, port):
        run("g.addV().iterate()", port)
        wait_until(lambda: "tx.commit" in docker("exec", name, "ls", "/tmp/metrics"))


@probe
def change_stream():
    # Only a transaction that names a log identifier reaches the processor.
    watch = (
        "seen = java.util.Collections.synchronizedList([]);"
        " logs = org.janusgraph.core.JanusGraphFactory.openTransactionLog(graph);"
        " logs.addLogProcessor('feed').setProcessorIdentifier('probe')"
        ".setStartTime(java.time.Instant.now().minusSeconds(60)).addProcessor({ t, id, changes ->"
        " changes.getVertices(org.janusgraph.core.log.Change.ADDED)"
        ".each { seen.add(it.label()) } }"
        " as org.janusgraph.core.log.ChangeProcessor).build();"
        " tx = graph.buildTransaction().logIdentifier('feed').start();"
        " tx.addVertex('watched'); tx.commit();"
        " g.addV('unwatched').iterate(); g.tx().commit();"
        " end = System.currentTimeMillis() + 40000;"
        " while (seen.isEmpty() && System.currentTimeMillis() < end) { Thread.sleep(200) };"
        " Thread.sleep(8000); out = new ArrayList(seen); logs.shutdown(); out"
    )
    assert run(watch) == ["watched"]


if __name__ == "__main__":
    with server_with() as (main_name, main_port):
        main("JanusGraph", VERSION)
