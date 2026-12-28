# /// script
# requires-python = ">=3.12"
# dependencies = ["neo4j==6.4.1"]
# ///
"""Confirms ArcadeDB features by running them. Needs Docker: uv run probes/probe_arcadedb.py"""

import base64
import itertools
import json
import subprocess
import tempfile
import urllib.request
from pathlib import Path
from urllib.error import HTTPError

from common import container, main, probe, refused, wait_until
from neo4j import GraphDatabase

VERSION = "26.12.1"
IMAGE = f"arcadedata/arcadedb:{VERSION}"
# The server image has no Java compiler, which the embedded probe needs.
JDK = "eclipse-temurin:25.0.5.1_2-jdk"
PLUGINS = (
    "Bolt:com.arcadedb.bolt.BoltProtocolPlugin,"
    "Prometheus:com.arcadedb.metrics.prometheus.PrometheusMetricsPlugin"
)
OPTIONS = (
    "-e",
    f"JAVA_OPTS=-Darcadedb.server.rootPassword=probe-secret -Darcadedb.server.plugins={PLUGINS}",
    "-e",
    "ARCADEDB_OPTS_MEMORY=-Xms256m -Xmx1g",
    "-p",
    "127.0.0.1::7687",
)
names = (f"probe{i}" for i in itertools.count())
server_id: str
server_port: int


def request(path, body=None, user="root", password="probe-secret", session=None, port=None):
    """One request to the HTTP API. An error status raises with the server's message."""
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    headers = {"Authorization": f"Basic {token}", "Content-Type": "application/json"}
    if session:
        headers["arcadedb-session-id"] = session
    url = f"http://127.0.0.1:{port or server_port}{path}"
    data = None if body is None else json.dumps(body).encode()
    try:
        return urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=60)
    except HTTPError as error:
        raise RuntimeError(f"{error.code} {error.read().decode()}") from None


def call(path, body=None, **options) -> dict:
    return json.load(request(path, body, **options))


def sql(db: str, command: str, language: str = "sql", **options) -> list:
    body = {"language": language, "command": command}
    return call(f"/api/v1/command/{db}", body, **options)["result"]


def cypher(db: str, command: str, **options) -> list:
    return sql(db, command, "opencypher", **options)


def database(*setup: str, language: str = "sql") -> str:
    """A new database after running the setup commands."""
    db = next(names)
    call("/api/v1/server", {"command": f"create database {db}"})
    for command in setup:
        sql(db, command, language)
    return db


def graph(*setup: str) -> str:
    return database(*setup, language="opencypher")


def inside(*command: str) -> str:
    """Runs a command in the server's container."""
    run = ["docker", "exec", server_id, *command]
    done = subprocess.run(run, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


def published(name: str, port: int) -> int:
    listing = ["docker", "port", name, str(port)]
    address = subprocess.run(listing, check=True, capture_output=True, text=True).stdout
    return int(address.split()[0].rsplit(":", 1)[1])


@probe
def property_graph():
    db = graph("CREATE (:A {x: 1})-[:R {y: 2}]->(:B)")
    assert cypher(db, "MATCH (a:A)-[r:R]->(:B) RETURN a.x AS x, r.y AS y") == [{"x": 1, "y": 2}]


@probe
def rdf():
    db = database()
    triple = "<http://ex.org/a> <http://ex.org/knows> <http://ex.org/b> .\\n"
    inside("sh", "-c", f"printf '{triple}' > /tmp/g.nt")
    assert sql(db, "IMPORT DATABASE file:///tmp/g.nt")[0]["createdEdges"] == 1
    query = "MATCH (a)-[r]->(b) RETURN a.id AS s, r.label AS p, b.id AS o"
    triple = {"s": "http://ex.org/a", "p": "http://ex.org/knows", "o": "http://ex.org/b"}
    assert cypher(db, query) == [triple]
    refused(lambda: sql(db, "SELECT * WHERE { ?s ?p ?o }", "sparql"), "'sparql' was not found")


@probe
def typed_schema():
    db = database(
        "CREATE VERTEX TYPE City",
        "CREATE EDGE TYPE Road",
        "CREATE PROPERTY City.people INTEGER",
        "CREATE PROPERTY Road.km INTEGER",
        "CREATE VERTEX City SET people = 1",
    )
    refused(lambda: sql(db, "CREATE VERTEX City SET people = 'many'"), "Cannot convert")
    road = "CREATE EDGE Road FROM (SELECT FROM City) TO (SELECT FROM City) SET km = 'far'"
    refused(lambda: sql(db, road), "Cannot convert")


@probe
def constraints():
    db = database(
        "CREATE VERTEX TYPE P",
        "CREATE PROPERTY P.id INTEGER (mandatory true, notnull true, min 0)",
        "CREATE INDEX ON P (id) UNIQUE",
        "CREATE VERTEX P SET id = 1",
    )
    refused(lambda: sql(db, "CREATE VERTEX P SET id = 1"), "duplicated key")
    refused(lambda: sql(db, "CREATE VERTEX P SET x = 1"), "mandatory")
    refused(lambda: sql(db, "CREATE VERTEX P SET id = -1"), "less than 0")


@probe
def nested_values():
    db = database("CREATE VERTEX TYPE N")
    sql(db, "CREATE VERTEX N SET list = [1, [2, 3]], map = {'x': {'y': 1}}")
    assert sql(db, "SELECT list, map.x.y AS y FROM N") == [{"list": [1, [2, 3]], "y": 1}]


@probe
def temporal_spatial():
    db = database("CREATE DOCUMENT TYPE D", "CREATE PROPERTY D.at DATETIME")
    assert sql(db, "SELECT sysdate().type() AS t") == [{"t": "DATETIME"}]
    # Geometries are text, and there is no geometry property type.
    query = "SELECT geo.point(34, 32).type() AS t, geo.point(34, 32) AS p"
    assert sql(db, query) == [{"t": "STRING", "p": "POINT (34 32)"}]
    refused(lambda: sql(db, "CREATE PROPERTY D.p POINT"), "Type.POINT")
    query = "SELECT geo.distance(geo.point(34, 32), geo.point(34, 33)) AS d"
    assert 110_000 < sql(db, query)[0]["d"] < 112_500


@probe
def opencypher():
    db = graph("UNWIND range(1, 4) AS i MERGE (:N {id: i})", "MATCH (n:N {id: 4}) DELETE n")
    query = "MATCH (n:N) WITH n ORDER BY n.id DESC RETURN collect(n.id) AS ids, sum(n.id) AS s"
    assert cypher(db, query) == [{"ids": [3, 2, 1], "s": 6}]


@probe
def gql():
    # INSERT, LET and FILTER come from GQL.
    db = graph("INSERT (:N {id: 1})-[:R]->(:N {id: 2})")
    query = "MATCH (n:N) LET x = n.id FILTER x > 1 RETURN x"
    assert cypher(db, query) == [{"x": 2}]
    query = "MATCH ANY SHORTEST (a:N {id: 1})-[:R]->{1,3}(b:N {id: 2}) RETURN b.id"
    refused(lambda: cypher(db, query), "not supported")
    refused(lambda: cypher(db, "MATCH (n:N) NEXT RETURN 1"), "not yet supported")


CHAIN = (
    "UNWIND range(1, 5) AS i CREATE (:N {id: i})",
    "MATCH (a:N), (b:N) WHERE b.id = a.id + 1 CREATE (a)-[:R]->(b)",
)


@probe
def variable_length_paths():
    query = "MATCH (:N {id: 1})-[:R*1..3]->(b) RETURN b.id AS id ORDER BY id"
    assert cypher(graph(*CHAIN), query) == [{"id": 2}, {"id": 3}, {"id": 4}]


@probe
def shortest_paths():
    query = "MATCH p = shortestPath((a:N {id: 1})-[:R*]->(b:N {id: 5})) RETURN length(p) AS n"
    assert cypher(graph(*CHAIN), query) == [{"n": 4}]
    # The direct road is longer than the detour.
    roads = graph(
        "CREATE (a:N {id: 1})-[:R {km: 10}]->(b:N {id: 2}),"
        " (a)-[:R {km: 1}]->(:N {id: 3})-[:R {km: 1}]->(b)"
    )
    query = (
        "MATCH (a:N {id: 1}), (b:N {id: 2}) CALL algo.dijkstra(a, b, 'R', 'km')"
        " YIELD path, weight RETURN length(path) AS n, weight"
    )
    assert cypher(roads, query) == [{"n": 2, "weight": 2}]


@probe
def user_functions():
    db = database()
    sql(db, "DEFINE FUNCTION my.twice 'SELECT :x * 2' PARAMETERS [x] LANGUAGE sql")
    sql(db, 'DEFINE FUNCTION js.triple "return x * 3" PARAMETERS [x] LANGUAGE js')
    assert sql(db, "SELECT `my.twice`(21) AS a, `js.triple`(14) AS b") == [{"a": 42, "b": 42}]


@probe
def graph_algorithms():
    db = graph("CREATE (:N)-[:R]->(:N), (:N)")
    query = "CALL algo.pagerank({}) YIELD node, score RETURN count(node) AS c"
    assert cypher(db, query) == [{"c": 3}]
    query = "CALL algo.wcc() YIELD componentId RETURN count(DISTINCT componentId) AS c"
    assert cypher(db, query) == [{"c": 2}]
    query = "CALL algo.betweenness() YIELD node, score RETURN count(node) AS c"
    assert cypher(db, query) == [{"c": 3}]


def vector_database() -> str:
    db = database(
        "CREATE VERTEX TYPE D",
        "CREATE VERTEX TYPE X",
        "CREATE EDGE TYPE R",
        "CREATE PROPERTY D.v ARRAY_OF_FLOATS",
        "CREATE INDEX ON D (v) LSM_VECTOR METADATA {dimensions: 2, similarity: 'EUCLIDEAN'}",
        "CREATE VERTEX D SET id = 1, v = [1.0, 0.0]",
        "CREATE VERTEX D SET id = 2, v = [0.0, 9.0]",
        "CREATE VERTEX X SET name = 'near'",
        "CREATE EDGE R FROM (SELECT FROM D WHERE id = 1) TO (SELECT FROM X)",
    )
    return db


@probe
def vector_index():
    db = vector_database()
    indexes = sql(db, "SELECT FROM schema:indexes")
    assert "LSM_VECTOR" in [index.get("indexType") for index in indexes], indexes
    found = sql(db, "SELECT expand(vectorNeighbors('D[v]', [1.0, 0.1], 1))")
    assert [row["id"] for row in found] == [1]


@probe
def graph_vector_queries():
    # One SQL statement: nearest vertex by vector, then along its edge.
    query = (
        "SELECT expand(out('R')) FROM (SELECT FROM D WHERE @rid IN"
        " (SELECT @rid FROM (SELECT expand(vectorNeighbors('D[v]', [1.0, 0.1], 1)))))"
    )
    assert [row["name"] for row in sql(vector_database(), query)] == ["near"]


@probe
def full_text_index():
    db = database(
        "CREATE DOCUMENT TYPE T",
        "CREATE PROPERTY T.t STRING",
        "CREATE INDEX ON T (t) FULL_TEXT",
        "INSERT INTO T SET id = 1, t = 'a long text that mentions a graph once among many words'",
        "INSERT INTO T SET id = 2, t = 'Graph databases store a graph'",
        "INSERT INTO T SET id = 3, t = 'cooking'",
    )
    query = "SELECT id FROM T WHERE SEARCH_INDEX('T[t]', 'graph') = true ORDER BY $score DESC"
    assert sql(db, query) == [{"id": 2}, {"id": 1}]


@probe
def property_indexes():
    db = database(
        "CREATE DOCUMENT TYPE N",
        "CREATE PROPERTY N.id INTEGER",
        "CREATE INDEX ON N (id) NOTUNIQUE",
    )
    for i in range(1, 11):
        sql(db, f"INSERT INTO N SET id = {i}")
    query = "SELECT id FROM N WHERE id > 8 ORDER BY id"
    assert "FETCH FROM INDEX" in str(sql(db, "EXPLAIN " + query)) + explain(db, "EXPLAIN " + query)
    assert sql(db, query) == [{"id": 9}, {"id": 10}]


def explain(db: str, command: str, language: str = "sql") -> str:
    return call(f"/api/v1/command/{db}", {"language": language, "command": command})["explain"]


@probe
def query_plans():
    db = graph("CREATE (:N)")
    query = "MATCH (n:N) RETURN n"
    assert "NodeByLabelScan" in explain(db, "EXPLAIN " + query, "opencypher")
    assert "Execution Time" in explain(db, "PROFILE " + query, "opencypher")


def begin(db: str, level: str = "READ_COMMITTED") -> str:
    """Starts a transaction over several requests. Gives its session id."""
    reply = request(f"/api/v1/begin/{db}", {"isolationLevel": level})
    return reply.headers["arcadedb-session-id"]


def count(db: str, kind: str, **options) -> int:
    return sql(db, f"SELECT count(*) AS c FROM {kind}", **options)[0]["c"]


def setting(db: str, key: str):
    settings = sql(db, "SELECT FROM schema:database")[0]["settings"]
    return next(s["value"] for s in settings if s["key"] == key)


@probe
def acid():
    db = database("CREATE DOCUMENT TYPE N")
    for end, kept in (("rollback", 0), ("commit", 2)):
        session = begin(db)
        sql(db, "INSERT INTO N", session=session)
        sql(db, "INSERT INTO N", session=session)
        request(f"/api/v1/{end}/{db}", {}, session=session)
        assert count(db, "N") == kept
    # By default the log is not flushed to disk at commit.
    assert setting(db, "arcadedb.txWalFlush") == 0


@probe
def isolation_level():
    db = database("CREATE DOCUMENT TYPE N", "INSERT INTO N SET v = 1")
    session = begin(db, "REPEATABLE_READ")
    assert sql(db, "SELECT v FROM N", session=session) == [{"v": 1}]
    sql(db, "UPDATE N SET v = 2")
    assert sql(db, "SELECT v FROM N") == [{"v": 2}]
    assert sql(db, "SELECT v FROM N", session=session) == [{"v": 1}]
    request(f"/api/v1/rollback/{db}", {}, session=session)
    refused(lambda: begin(db, "SERIALIZABLE"), "accepted values")


@probe
def concurrent_writers():
    db = database("CREATE DOCUMENT TYPE A", "CREATE DOCUMENT TYPE B")
    first, second = begin(db), begin(db)
    # Both transactions have written before either one commits.
    sql(db, "INSERT INTO A", session=first)
    sql(db, "INSERT INTO B", session=second)
    request(f"/api/v1/commit/{db}", {}, session=first)
    request(f"/api/v1/commit/{db}", {}, session=second)
    assert count(db, "A") == 1 and count(db, "B") == 1


@probe
def durability_settings():
    db = database("CREATE DOCUMENT TYPE N")
    for flush in (2, 1, 0):
        sql(db, f"ALTER DATABASE `arcadedb.txWalFlush` {flush}")
        assert setting(db, "arcadedb.txWalFlush") == flush
        sql(db, "INSERT INTO N")


@probe
def on_disk():
    with container(IMAGE, 2480, *OPTIONS) as (name, port):
        wait_until(lambda: call("/api/v1/server", port=port), 60)
        call("/api/v1/server", {"command": "create database kept"}, port=port)
        sql("kept", "CREATE DOCUMENT TYPE N", port=port)
        sql("kept", "INSERT INTO N SET x = 1", port=port)
        subprocess.run(["docker", "restart", name], check=True, capture_output=True)
        port = published(name, 2480)
        wait_until(lambda: call("/api/v1/server", port=port), 60)
        query = "SELECT x FROM N"
        wait_until(lambda: sql("kept", query, port=port) == [{"x": 1}])


EMBEDDED = """
import com.arcadedb.database.DatabaseFactory;

public class Embedded {
  public static void main(String[] args) {
    try (var factory = new DatabaseFactory("/tmp/db"); var db = factory.create()) {
      db.transaction(() -> db.command("opencypher", "CREATE (:N {x: 42})"));
      var found = db.query("opencypher", "MATCH (n:N) RETURN n.x AS x");
      System.out.println("answer " + found.next().<Object>getProperty("x"));
    }
  }
}
"""


@probe
def embedded():
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder, "Embedded.java")
        source.write_text(EMBEDDED)
        copy = ["docker", "cp", f"{server_id}:/home/arcadedb/lib", folder]
        subprocess.run(copy, check=True, capture_output=True)
        run = ["docker", "run", "--rm", "--memory", "1g", "--network", "none"]
        run += ["-v", f"{folder}:/app:ro", JDK, "java", "--add-modules", "jdk.incubator.vector"]
        run += ["-Xmx512m", "-cp", "/app/lib/*", "/app/Embedded.java"]
        done = subprocess.run(run, capture_output=True, text=True, timeout=600)
        assert "answer 42" in done.stdout, done.stdout + done.stderr


@probe
def server():
    assert call("/api/v1/server")["version"].startswith(VERSION)


@probe
def container_image():
    assert call("/api/v1/server")["serverName"]  # every probe here runs in the image


@probe
def http_api():
    assert cypher(database(), "RETURN 40 + 2 AS n") == [{"n": 42}]


@probe
def bolt():
    db = database()
    address = f"bolt://127.0.0.1:{published(server_id, 7687)}"
    with GraphDatabase.driver(address, auth=("root", "probe-secret")) as driver:
        records = driver.execute_query("RETURN 40 + 2 AS n", database_=db).records
        assert records[0]["n"] == 42


@probe
def command_line():
    db = database("CREATE DOCUMENT TYPE N")
    connect = f"connect remote:localhost/{db} root probe-secret"
    # The console can exit before all its output is written, so ask the server what it ran.
    inside("bin/console.sh", "-b", f"{connect}; insert into N set x = 40 + 2; exit")
    assert sql(db, "SELECT x FROM N") == [{"x": 42}]


@probe
def other_languages():
    db = database("CREATE VERTEX TYPE Person", "CREATE VERTEX Person SET id = 7")
    assert sql(db, "SELECT id FROM Person") == [{"id": 7}]
    assert sql(db, "g.V().hasLabel('Person').values('id')", "gremlin") == [{"result": 7}]
    sql(db, "type Query { byId(id: Int): Person } type Person { id: Int }", "graphql")
    assert sql(db, "{ byId(id: 7) { id } }", "graphql")[0]["id"] == 7
    mongo = '{"collection": "Person", "query": {"id": 7}}'
    assert sql(db, mongo, "mongo") == [{"id": 7}]
    sql(db, "SET greeting hello", "redis")
    assert sql(db, "GET greeting", "redis") == [{"value": "hello"}]


@probe
def object_storage():
    # Even a backup can only go to a local file.
    db = database()
    command = "BACKUP DATABASE http://127.0.0.1/backup.zip"
    refused(lambda: sql(db, command), "Backup to remote URLs is not supported")


@probe
def slow_query_log():
    db = database("CREATE DOCUMENT TYPE N")

    def profiler(action: str) -> dict:
        return call("/api/v1/server", {"command": f"profiler {action}"})

    # The profiler sees only what runs while it is switched on.
    sql(db, "SELECT FROM N")
    profiler("start")
    sql(db, "SELECT FROM N")
    assert profiler("results")["totalQueries"] == 1
    assert profiler("stop")["recording"] is False
    # No setting names a slow-query log or a time limit for one.
    settings = call("/api/v1/server?mode=default")["settings"]
    assert not [s["key"] for s in settings if "slowquery" in s["key"].lower()]


@probe
def bulk_import():
    db = database()
    inside("sh", "-c", "printf 'name,age\\nAda,36\\nBo,41\\n' > /tmp/people.csv")
    sql(db, "IMPORT DATABASE file:///tmp/people.csv WITH vertexType = 'Person'")
    query = "SELECT name, age FROM Person ORDER BY age"
    assert sql(db, query) == [{"name": "Ada", "age": 36}, {"name": "Bo", "age": 41}]


@probe
def export():
    db = graph("CREATE (:City {name: 'Malmö'})-[:IN]->(:Country)")
    for kind, mark in (("jsonl", '"City"'), ("graphml", "<edge ")):
        sql(db, f"EXPORT DATABASE file://{db}.{kind}.tgz WITH format = '{kind}'")
        text = inside("zcat", f"exports/{db}.{kind}.tgz")
        assert "Malmö" in text and mark in text, text


@probe
def metrics():
    assert "# TYPE arcadedb_" in request("/prometheus").read().decode()


@probe
def authentication():
    refused(lambda: call("/api/v1/server", password="wrong-password"), "401")


@probe
def role_based_access():
    db = database("CREATE DOCUMENT TYPE N", "INSERT INTO N")
    user = {"name": "reader", "password": "reader-pass", "databases": {db: ["r"]}}
    call("/api/v1/server", {"command": "create user " + json.dumps(user)})
    group = {
        "database": db,
        "name": "r",
        "resultSetLimit": -1,
        "readTimeout": -1,
        "access": [],
        "types": {"*": {"access": ["readRecord"]}},
    }
    call("/api/v1/server/groups", group)
    reader = {"user": "reader", "password": "reader-pass"}
    assert count(db, "N", **reader) == 1
    refused(lambda: sql(db, "INSERT INTO N", **reader), "not allowed to create")


if __name__ == "__main__":
    with container(IMAGE, 2480, *OPTIONS) as (server_id, server_port):
        wait_until(lambda: call("/api/v1/server"), 60)
        main("ArcadeDB", VERSION)
