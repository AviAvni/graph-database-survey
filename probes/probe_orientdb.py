# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Confirms OrientDB features by running them. Needs Docker: uv run probes/probe_orientdb.py"""

import base64
import functools
import gzip
import itertools
import json
import socket
import subprocess
import tempfile
import urllib.request
from pathlib import Path
from urllib.error import HTTPError

from common import container, main, probe, refused, wait_until

VERSION = "3.2.59"
IMAGE = f"orientdb:{VERSION}"
OPTIONS = ("-e", "ORIENTDB_ROOT_PASSWORD=rootpwd")
names = (f"probe{i}" for i in itertools.count())
server_id: str
server_port: int


def request(path, body=None, method=None, user="root", password="rootpwd", port=None) -> bytes:
    """One request to the HTTP API. An error status raises with the server's message."""
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    url = f"http://127.0.0.1:{port or server_port}{path}"
    data = None if body is None else json.dumps(body).encode()
    new = urllib.request.Request(url, data, {"Authorization": f"Basic {token}"}, method=method)
    try:
        return urllib.request.urlopen(new, timeout=60).read()
    except HTTPError as error:
        raise RuntimeError(f"{error.code} {error.read().decode()}") from None


def sql(db: str, command: str, **options) -> list:
    reply = request(f"/command/{db}/sql", {"command": command}, **options)
    return json.loads(reply)["result"]


def script(db: str, *statements: str) -> list:
    operation = {"type": "script", "language": "sql", "script": list(statements)}
    body = {"transaction": False, "operations": [operation]}
    return json.loads(request(f"/batch/{db}", body))["result"]


def database(*setup: str, storage: str = "plocal", port=None) -> str:
    """A new database after running the setup commands."""
    db = next(names)
    request(f"/database/{db}/{storage}", method="POST", port=port)
    for command in setup:
        sql(db, command, port=port)
    return db


def inside(*command: str) -> str:
    """Runs a command in the server's container."""
    run = ["docker", "exec", server_id, *command]
    done = subprocess.run(run, capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


def ids(rows: list) -> list:
    return [row["id"] for row in rows]


def chain() -> str:
    """Vertices 1 to 5 linked in a row."""
    return database(
        "CREATE CLASS N EXTENDS V",
        "CREATE CLASS R EXTENDS E",
        *(f"CREATE VERTEX N SET id = {i}" for i in range(1, 6)),
        *(link(i, i + 1) for i in range(1, 5)),
    )


def link(a: int, b: int, km: int = 1) -> str:
    ends = f"FROM (SELECT FROM N WHERE id = {a}) TO (SELECT FROM N WHERE id = {b})"
    return f"CREATE EDGE R {ends} SET km = {km}"


@probe
def property_graph():
    db = chain()
    query = "MATCH {class: N, as: a, where: (id = 1)}.outE('R'){as: r}.inV(){as: b}"
    assert sql(db, f"{query} RETURN a.id AS a, r.km AS km, b.id AS b") == [
        {"a": 1, "km": 1, "b": 2}
    ]


@probe
def typed_schema():
    db = database(
        "CREATE CLASS City EXTENDS V",
        "CREATE CLASS Road EXTENDS E",
        "CREATE PROPERTY City.people INTEGER",
        "CREATE PROPERTY Road.km INTEGER",
        "CREATE VERTEX City SET people = 1",
    )
    refused(lambda: sql(db, "CREATE VERTEX City SET people = 'many'"), "NumberFormatException")
    road = "CREATE EDGE Road FROM (SELECT FROM City) TO (SELECT FROM City) SET km = 'far'"
    refused(lambda: sql(db, road), "NumberFormatException")


@probe
def constraints():
    db = database(
        "CREATE CLASS P EXTENDS V",
        "CREATE PROPERTY P.id INTEGER (MANDATORY TRUE, NOTNULL TRUE, MIN 0)",
        "CREATE INDEX P.id UNIQUE",
        "CREATE VERTEX P SET id = 1",
    )
    refused(lambda: sql(db, "CREATE VERTEX P SET id = 1"), "duplicated key")
    refused(lambda: sql(db, "CREATE VERTEX P SET x = 1"), "mandatory")
    refused(lambda: sql(db, "CREATE VERTEX P SET id = null"), "cannot be null")
    refused(lambda: sql(db, "CREATE VERTEX P SET id = -1"), "less than 0")


@probe
def nested_values():
    db = database("CREATE VERTEX V SET list = [1, [2, 3]], map = {'x': {'y': 1}}")
    query = "SELECT list, map.x.y AS y FROM V"
    assert sql(db, query) == [{"list": [1, [2, 3]], "y": 1}]


@probe
def temporal_spatial():
    db = database(
        "CREATE CLASS D",
        "CREATE PROPERTY D.d DATE",
        "CREATE PROPERTY D.p EMBEDDED OPoint",
        "INSERT INTO D SET d = '2026-12-27', p = ST_GeomFromText('POINT(34 32)')",
    )
    query = "SELECT d.format('yyyy') AS year, ST_AsText(p) AS p FROM D"
    assert sql(db, query) == [{"year": "2026", "p": "POINT (34 32)"}]
    refused(lambda: sql(db, "INSERT INTO D SET d = 'soon'"), "date")
    refused(lambda: sql(db, "INSERT INTO D SET p = 'there'"), "convert value")


@probe
def variable_length_paths():
    query = (
        "MATCH {class: N, where: (id = 1)}.out('R')"
        "{as: b, while: ($depth < 3), where: ($depth > 0)} RETURN b.id AS id"
    )
    assert sorted(ids(sql(chain(), query))) == [2, 3, 4]


@probe
def shortest_paths():
    db = chain()
    ends = "(SELECT FROM N WHERE id = 1), (SELECT FROM N WHERE id = 5)"
    path = f"SELECT expand(shortestPath({ends}, 'OUT', 'R'))"
    assert ids(sql(db, path)) == [1, 2, 3, 4, 5]
    # A direct road from 1 to 5 is shortest in hops, but longer in kilometres.
    sql(db, link(1, 5, 100))
    assert ids(sql(db, path)) == [1, 5]
    assert ids(sql(db, f"SELECT expand(dijkstra({ends}, 'km', 'OUT'))")) == [1, 2, 3, 4, 5]


@probe
def user_functions():
    db = database(
        "CREATE FUNCTION twice 'SELECT :x * 2 AS y' PARAMETERS [x] IDEMPOTENT true LANGUAGE sql"
    )
    assert sql(db, "SELECT twice(21)[0].y AS y") == [{"y": 42}]


@probe
def full_text_index():
    db = database(
        "CREATE CLASS T",
        "CREATE PROPERTY T.t STRING",
        "CREATE INDEX T.t ON T(t) FULLTEXT ENGINE LUCENE",
        "INSERT INTO T SET id = 1, t = 'a long text that mentions a graph once among many words'",
        "INSERT INTO T SET id = 2, t = 'Graph databases store a graph'",
        "INSERT INTO T SET id = 3, t = 'cooking'",
    )
    query = "SELECT id FROM T WHERE SEARCH_CLASS('GRAPH') = true ORDER BY $score DESC"
    assert ids(sql(db, query)) == [2, 1]


def indexed() -> str:
    return database(
        "CREATE CLASS N",
        "CREATE PROPERTY N.id INTEGER",
        "CREATE INDEX N.id NOTUNIQUE",
        *(f"INSERT INTO N SET id = {i}" for i in range(1, 11)),
    )


def plan(db: str, command: str) -> str:
    return sql(db, command)[0]["executionPlan"]["prettyPrint"]


@probe
def property_indexes():
    db = indexed()
    query = "SELECT id FROM N WHERE id > 8"
    assert "FETCH FROM INDEX N.id" in plan(db, f"EXPLAIN {query}")
    assert sorted(ids(sql(db, query))) == [9, 10]


@probe
def query_plans():
    db = indexed()
    assert "FETCH FROM INDEX" in plan(db, "EXPLAIN SELECT FROM N WHERE id > 8")
    assert "s)" in plan(db, "PROFILE SELECT FROM N WHERE id > 8")  # time spent per step


def global_setting(key: str, port=None):
    settings = json.loads(request("/server", port=port))["globalProperties"]
    return next(s["value"] for s in settings if s["key"] == key)


@probe
def acid():
    db = database("CREATE CLASS N")
    for end, kept in (("ROLLBACK", 0), ("COMMIT", 2)):
        script(db, "BEGIN", "INSERT INTO N SET x = 1", "INSERT INTO N SET x = 2", end)
        assert sql(db, "SELECT count(*) AS c FROM N") == [{"c": kept}]
    # The log is flushed about once a second, not at each commit.
    assert global_setting("storage.wal.commitTimeout") == 1000


@probe
def durability_settings():
    changed = ("-e", "ORIENTDB_SETTINGS=-Dstorage.wal.commitTimeout=10")
    with container(IMAGE, 2480, *OPTIONS, *changed) as (_, port):
        wait_until(lambda: request("/server", port=port), 90)
        assert global_setting("storage.wal.commitTimeout", port) == 10


@probe
def in_memory():
    db = database("CREATE CLASS N", "INSERT INTO N SET x = 1", storage="memory")
    assert sql(db, "SELECT x FROM N") == [{"x": 1}]
    assert db not in inside("ls", "/orientdb/databases").split()


@probe
def on_disk():
    with container(IMAGE, 2480, *OPTIONS) as (name, port):
        wait_until(lambda: request("/server", port=port), 90)
        kept = database("CREATE CLASS N", "INSERT INTO N SET x = 1", port=port)
        gone = database("CREATE CLASS N", storage="memory", port=port)
        subprocess.run(["docker", "restart", name], check=True, capture_output=True)
        listing = ["docker", "port", name, "2480"]
        address = subprocess.run(listing, check=True, capture_output=True, text=True).stdout
        port = int(address.split()[0].rsplit(":", 1)[1])
        wait_until(lambda: request("/server", port=port), 90)
        assert sql(kept, "SELECT x FROM N", port=port) == [{"x": 1}]
        listed = json.loads(request("/listDatabases", port=port))["databases"]
        assert kept in listed and gone not in listed


EMBEDDED = """
import com.orientechnologies.orient.core.db.*;
import com.orientechnologies.orient.core.db.document.ODatabaseDocument;
import com.orientechnologies.orient.core.sql.executor.OResult;
import com.orientechnologies.orient.core.sql.executor.OResultSet;
import java.util.concurrent.*;

public class Embedded {
  static Object ask(ODatabaseSession db, String query) {
    try (OResultSet rows = db.query(query)) {
      return rows.next().getProperty("v");
    }
  }

  public static void main(String[] args) throws Exception {
    OrientDB orient = new OrientDB("embedded:/tmp/embedded", OrientDBConfig.defaultConfig());
    orient.execute("create database d plocal users (admin identified by 'pw' role admin)").close();
    ODatabaseSession db = orient.open("d", "admin", "pw");
    db.command("create class N").close();
    db.command("create class M").close();
    db.command("insert into N set v = 42").close();
    System.out.println("embedded " + ask(db, "select v from N"));

    // Both transactions have written before either one commits.
    ODatabaseSession other = orient.open("d", "admin", "pw");
    db.activateOnCurrentThread();
    db.begin();
    db.command("insert into N set v = 1").close();
    other.activateOnCurrentThread();
    other.begin();
    other.command("insert into M set v = 1").close();
    other.commit();
    db.activateOnCurrentThread();
    db.commit();
    System.out.println("writers " + ask(db, "select count(*) as v from N")
        + " " + ask(db, "select count(*) as v from M"));

    final BlockingQueue<Object> seen = new LinkedBlockingQueue<>();
    db.live("select from M", new OLiveQueryResultListener() {
      public void onCreate(ODatabaseDocument d, OResult r) { seen.add(r.getProperty("v")); }
      public void onUpdate(ODatabaseDocument d, OResult before, OResult after) {}
      public void onDelete(ODatabaseDocument d, OResult r) {}
      public void onError(ODatabaseDocument d,
          com.orientechnologies.common.exception.OException e) {}
      public void onEnd(ODatabaseDocument d) {}
    });
    db.command("insert into M set v = 7").close();
    System.out.println("live " + seen.poll(30, TimeUnit.SECONDS));
    System.exit(0);
  }
}
"""


@functools.cache
def embedded_output() -> str:
    """Compiles and runs a Java program that uses the database as a library."""
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder, "Embedded.java")
        source.write_text(EMBEDDED)
        copy = ["docker", "cp", str(source), f"{server_id}:/tmp/Embedded.java"]
        subprocess.run(copy, check=True, capture_output=True)
    build = 'cd /tmp && javac -cp "/orientdb/lib/*" Embedded.java'
    return inside("sh", "-c", f'{build} && java -Xmx512m -cp "/orientdb/lib/*:." Embedded')


@probe
def embedded():
    assert "embedded 42" in embedded_output()


@probe
def concurrent_writers():
    assert "writers 2 1" in embedded_output()


@probe
def change_stream():
    assert "live 7" in embedded_output()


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
    with container(IMAGE, 2424, *OPTIONS, "-p", "127.0.0.1::2480") as (name, binary):
        listing = ["docker", "port", name, "2480"]
        address = subprocess.run(listing, check=True, capture_output=True, text=True).stdout
        http = int(address.split()[0].rsplit(":", 1)[1])
        wait_until(lambda: request("/server", port=http), 90)
        for port in (binary, http):
            assert not answers_bolt(port), "Bolt answered: update the entry"


@probe
def object_storage():
    # Databases are local files or memory. There is no object store kind.
    refused(lambda: database(storage="s3"), "'s3' storage mode does not exist")


@probe
def server():
    exported = gzip.decompress(request(f"/export/{database()}"))
    assert f'"engine-version":"{VERSION} '.encode() in exported


@probe
def container_image():
    assert "connections" in json.loads(request("/server"))  # every probe runs in the image


@probe
def http_api():
    assert sql(database(), "SELECT 'answer' AS a") == [{"a": "answer"}]


@probe
def command_line():
    db = database("CREATE CLASS N", "INSERT INTO N SET answer = 'fortytwo'")
    commands = f"connect remote:localhost/{db} root rootpwd; select from N"
    assert "fortytwo" in inside("/orientdb/bin/console.sh", commands)


@probe
def bulk_import():
    config = {
        "source": {"file": {"path": "/tmp/people.csv"}},
        "extractor": {"csv": {}},
        "transformers": [{"vertex": {"class": "Person"}}],
        "loader": {"orientdb": {"dbURL": "plocal:/tmp/imported", "dbType": "graph"}},
    }
    files = "printf 'name,age\\nAda,36\\nBo,41\\n' > /tmp/people.csv && echo \"$0\" > /tmp/etl.json"
    inside("sh", "-c", f"{files} && /orientdb/bin/oetl.sh /tmp/etl.json", json.dumps(config))
    commands = "connect plocal:/tmp/imported admin admin; select from Person"
    text = inside("/orientdb/bin/console.sh", commands)
    assert "Ada" in text and "Bo" in text and "2 item(s) found" in text, text


@probe
def export():
    name = next(names)
    console = "/orientdb/bin/console.sh"
    create = f"create database plocal:/tmp/{name}"
    inside(
        console,
        f"{create}; create class City extends V; create vertex City set name = 'Malmo';"
        f" export database /tmp/{name}",
    )
    # The file is meant for OrientDB's own import. It has stray commas that JSON forbids.
    text = inside("zcat", f"/tmp/{name}.json.gz")
    assert '"engine-version"' in text and '"Malmo"' in text
    refused(lambda: json.loads(text), "Expecting value")
    text = inside(console, f"{create}copy; import database /tmp/{name}.json.gz; select from City")
    assert "Malmo" in text and "1 item(s) found" in text, text


@probe
def authentication():
    db = database()
    refused(lambda: sql(db, "SELECT 1", password="wrong"), "401")


@probe
def role_based_access():
    db = database(
        "CREATE CLASS N",
        "INSERT INTO N SET x = 1",
        "CREATE USER looker IDENTIFIED BY lookerpwd ROLE reader",
    )
    looker = {"user": "looker", "password": "lookerpwd"}
    assert sql(db, "SELECT x FROM N", **looker) == [{"x": 1}]
    refused(lambda: sql(db, "INSERT INTO N SET x = 2", **looker), "does not have permission")


if __name__ == "__main__":
    with container(IMAGE, 2480, *OPTIONS) as (server_id, server_port):
        wait_until(lambda: request("/server"), 90)
        main("OrientDB", VERSION)
