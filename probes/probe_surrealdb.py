# /// script
# requires-python = ">=3.12"
# dependencies = ["psycopg[binary]==3.3.11"]
# ///
"""Confirms SurrealDB features by running them. Needs Docker: uv run probes/probe_surrealdb.py"""

import base64
import itertools
import json
import ssl
import subprocess
import tempfile
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import psycopg
from common import PLAIN_TEXT, container, main, probe, refused, wait_until

VERSION = "4.0.2"
IMAGE = (
    f"surrealdb/surrealdb:v{VERSION}"
    "@sha256:78f3d9b702c9c5b4d8b3906d53b9936c641d20c6427a1414978deda5523f47a6"
)
# Do not ask the project's server for the newest version.
QUIET = ("-e", "SURREAL_ONLINE_VERSION_CHECK=false")
ROOT = ("start", "--user", "root", "--pass", "secret")
STORE = "surrealkv:///tmp/db"
names = (f"probe{i}" for i in itertools.count())
box: str  # the id of the main container
port: int
pg_port: int


def http(at: int, path: str, body: str | None = None, headers=None, user="root", password="secret"):
    login = base64.b64encode(f"{user}:{password}".encode()).decode()
    send = {"Accept": "application/json", "Authorization": f"Basic {login}"} | (headers or {})
    scheme = "https" if at < 0 else "http"
    url = f"{scheme}://127.0.0.1:{abs(at)}{path}"
    request = urllib.request.Request(url, None if body is None else body.encode(), send)
    try:
        context = ssl._create_unverified_context()
        return urllib.request.urlopen(request, timeout=30, context=context).read().decode()
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"{error.code}: {error.read().decode()}") from None


class Database:
    """One database in one server."""

    def __init__(self, at: int | None = None, name: str | None = None, **login):
        self.at = at or port
        self.name = name or next(names)
        self.login = login

    def post(self, path: str, body: str) -> list:
        headers = {"surreal-ns": "main", "surreal-db": self.name}
        if "user" in self.login:
            headers |= {"surreal-auth-ns": "main", "surreal-auth-db": self.name}
        reply = json.loads(http(self.at, path, body, headers, **self.login))
        errors = [one["result"] for one in reply if one["status"] != "OK"]
        if errors:
            raise RuntimeError(errors)
        return [one["result"] for one in reply]

    def __call__(self, query: str):
        """The result of the last statement."""
        return self.post("/sql", query)[-1]

    def gql(self, query: str) -> list:
        return self.post("/gql", query)[-1]


def graph(*setup: str, at: int | None = None) -> Database:
    """A new database after running the setup queries."""
    new = Database(at)
    new(f"DEFINE DATABASE {new.name}")
    for query in setup:
        new(query)
    return new


@contextmanager
def server_with(store: str, *options: str, docker: tuple[str, ...] = ()):
    command = (*ROOT, *options, store)
    with container(IMAGE, 8000, *QUIET, *docker, command=command) as (name, at):
        wait_until(lambda: http(at, "/health") == "")
        yield name, at


def published(name: str, inner: int) -> int:
    listing = ["docker", "port", name, str(inner)]
    found = subprocess.run(listing, check=True, capture_output=True, text=True).stdout
    return int(found.split()[0].rsplit(":", 1)[1])


def cli(*arguments: str, send: str | None = None) -> str:
    """Runs the surreal command inside the main container."""
    run = ["docker", "exec", "-i", box, "/surreal", *arguments]
    done = subprocess.run(run, input=send, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr or done.stdout
    return done.stdout


def logs(name: str) -> str:
    done = subprocess.run(["docker", "logs", name], capture_output=True, text=True)
    return done.stdout + done.stderr


def pg(database: str, at: int | None = None) -> psycopg.Connection:
    """A connection over the PostgreSQL wire protocol."""
    return psycopg.connect(
        host="127.0.0.1", port=at or pg_port, user="root", password="secret",
        dbname=f"main/{database}", autocommit=True,
    )  # fmt: skip


PEOPLE = (
    "CREATE person:1 SET name = 'a'; CREATE person:2 SET name = 'b'",
    "RELATE person:1->knows->person:2 SET since = 2020",
)


@probe
def property_graph():
    db = graph(*PEOPLE)
    query = "SELECT ->knows.since AS since, ->knows->person.name AS name FROM ONLY person:1"
    assert db(query) == {"since": [2020], "name": ["b"]}


@probe
def typed_schema():
    db = graph("DEFINE TABLE t SCHEMAFULL; DEFINE FIELD x ON t TYPE int")
    refused(lambda: db("CREATE t SET x = 'text'"), "expected `int`")
    refused(lambda: db("CREATE t SET x = 1, y = 2"), "no such field")
    edge = graph("DEFINE TABLE r TYPE RELATION; DEFINE FIELD w ON r TYPE int", *PEOPLE)
    refused(lambda: edge("RELATE person:1->r->person:2 SET w = 'heavy'"), "expected `int`")


@probe
def constraints():
    db = graph(
        "DEFINE INDEX key ON p FIELDS id_number UNIQUE",
        "DEFINE FIELD id_number ON p TYPE int",
        "DEFINE FIELD age ON p TYPE int ASSERT $value > 0",
        "CREATE p SET id_number = 1, age = 3",
    )
    refused(lambda: db("CREATE p SET id_number = 1, age = 3"), "already contains")
    refused(lambda: db("CREATE p SET id_number = 2, age = -1"), "must conform")
    refused(lambda: db("CREATE p SET age = 3"), "expected `int` but found `none`")


@probe
def nested_values():
    db = graph("CREATE a:1 SET list = [1, [2, 3]], map = { a: { b: 4 } }")
    assert db("SELECT VALUE [list[1][0], map.a.b] FROM ONLY a:1") == [2, 4]


@probe
def temporal_spatial():
    db = graph("CREATE a:1 SET d = d'2026-12-27T00:00:00Z', p = (34, 32)")
    year, meters = db("SELECT VALUE [d.year(), geo::distance(p, (34, 33))] FROM ONLY a:1")
    assert year == 2026 and 110_000 < meters < 112_500


@probe
def opencypher():
    db = graph(*PEOPLE)
    refused(lambda: db("MATCH (n) RETURN n"), "parse error")
    refused(lambda: db.gql("CREATE (:person {name: 'c'})"), "`CREATE` statements are not")
    refused(lambda: db.gql("UNWIND [1] AS x RETURN x"), "expected a MATCH")


@probe
def gql():
    db = graph(*PEOPLE)
    query = "MATCH (a:person)-[k:knows]->(b:person) RETURN a.name, b.name"
    assert db.gql(query) == [{"a.name": "a", "b.name": "b"}]
    refused(lambda: db.gql("MATCH (a:person) LET x = a.name RETURN x"), "not supported yet")


@probe
def other_languages():
    # GraphQL builds its schema from the declared fields.
    fields = "DEFINE TABLE person SCHEMAFULL; DEFINE FIELD name ON person TYPE string"
    db = graph(fields, *PEOPLE)
    assert db("RETURN array::len((SELECT * FROM person))") == 2
    with pg(db.name) as sql:
        query = "SELECT name FROM person ORDER BY name DESC"
        assert sql.execute(query).fetchall() == [("b",), ("a",)]
    db("DEFINE CONFIG GRAPHQL AUTO")
    headers = {"surreal-ns": "main", "surreal-db": db.name, "Content-Type": "application/json"}
    body = json.dumps({"query": "{ persons { name } }"})
    reply = json.loads(http(port, "/graphql", body, headers))
    assert sorted(one["name"] for one in reply["data"]["persons"]) == ["a", "b"], reply


def chain() -> Database:
    return graph(
        "FOR $i IN 1..=5 { CREATE type::record('n', $i) }",
        "FOR $i IN 1..=4 { LET $a = type::record('n', $i);"
        " LET $b = type::record('n', $i + 1); RELATE $a->r->$b }",
    )


@probe
def variable_length_paths():
    assert sorted(chain()("RETURN n:1.{1..3+collect}->r->n")) == ["n:2", "n:3", "n:4"]


@probe
def shortest_paths():
    # The direct road is longer than the detour, and only the hop count is looked at.
    db = graph(
        "CREATE stop:a; CREATE stop:c; CREATE stop:t",
        "RELATE stop:a->road->stop:c SET km = 15; RELATE stop:c->road->stop:t SET km = 20",
        "RELATE stop:a->road->stop:t SET km = 60",
    )
    assert db("RETURN stop:a.{..+shortest=stop:t}(->road->stop)") == ["stop:t"]
    found = db.gql("MATCH ANY SHORTEST (a:stop)-[r:road]->+(b:stop) WHERE b = a RETURN r")
    assert found == []
    weighted = "RETURN stop:a.{..+shortest=stop:t+weight=($e.km)}(->($e=road)->stop)"
    refused(lambda: db(weighted), "unexpected option `weight`")
    cheapest = "MATCH ANY CHEAPEST (a:stop)-[r:road]->+(b:stop) COST r.km RETURN r"
    refused(lambda: db.gql(cheapest), "parse error")


@probe
def user_functions():
    db = graph("DEFINE FUNCTION fn::twice($x: int) { RETURN $x * 2 }")
    assert db("RETURN fn::twice(21)") == 42


VECTORS = (
    "DEFINE INDEX near ON d FIELDS v HNSW DIMENSION 2 DIST EUCLIDEAN",
    "CREATE d:1 SET v = [1, 0]; CREATE d:2 SET v = [0, 9]; CREATE x:1 SET name = 'near'",
    "RELATE d:1->link->x:1",
)
NEAREST = "FROM d WHERE v <|1,40|> [1, 0.1]"


@probe
def vector_index():
    db = graph(*VECTORS)
    wait_until(lambda: db(f"SELECT VALUE id {NEAREST}") == ["d:1"])
    assert "KnnScan" in db(f"EXPLAIN SELECT id {NEAREST}")


@probe
def graph_vector_queries():
    db = graph(*VECTORS)
    wait_until(lambda: db(f"SELECT VALUE ->link->x.name {NEAREST}") == [["near"]])


@probe
def full_text_index():
    db = graph(
        "DEFINE ANALYZER words TOKENIZERS blank, class FILTERS lowercase, snowball(english)",
        "DEFINE INDEX text ON d FIELDS t FULLTEXT ANALYZER words BM25",
        "CREATE d:1 SET t = 'a long text that mentions a graph once among many other words';"
        " CREATE d:2 SET t = 'graph databases store a graph'; CREATE d:3 SET t = 'cooking';"
        " CREATE d:4 SET t = 'sailing'; CREATE d:5 SET t = 'painting'",
    )
    query = "SELECT id, search::score(1) AS score FROM d WHERE t @1@ 'graphs' ORDER BY score DESC"
    wait_until(lambda: [row["id"] for row in db(query)] == ["d:2", "d:1"])


@probe
def property_indexes():
    db = graph("DEFINE INDEX by_x ON n FIELDS x", "FOR $i IN 1..=100 { CREATE n SET x = $i }")
    query = "SELECT VALUE x FROM n WHERE x > 90"
    assert "IndexScan" in db(f"EXPLAIN {query}")
    assert sorted(db(query)) == list(range(91, 101))


@probe
def query_plans():
    db = graph("CREATE n")
    assert "TableScan" in db("EXPLAIN SELECT * FROM n")
    assert "rows" in str(db("EXPLAIN ANALYZE SELECT * FROM n"))


@probe
def acid():
    db = graph("DEFINE TABLE t")
    refused(lambda: db("BEGIN; CREATE t; CREATE t; CANCEL"), "cancelled transaction")
    refused(lambda: db("BEGIN; CREATE t:1; THROW 'stop'; COMMIT"), "stop")
    assert db("SELECT * FROM t") == []
    db("BEGIN; CREATE t:1; CREATE t:2; COMMIT")
    assert len(db("SELECT * FROM t")) == 2
    assert "Sync mode: every transaction commit" in logs(box)


@probe
def isolation_level():
    on_disk_refuses = "BEGIN ISOLATION LEVEL SERIALIZABLE; CREATE t; COMMIT"
    refused(lambda: graph()(on_disk_refuses), "it offers SNAPSHOT")
    options = ("--postgres-bind", "0.0.0.0:5432")
    with server_with("memory", *options, docker=("-p", "127.0.0.1::5432")) as (name, at):
        db = graph("CREATE n:0", at=at)
        with pg(db.name, published(name, 5432)) as first:
            with pg(db.name, published(name, 5432)) as second:
                for one in (first, second):
                    one.execute("BEGIN ISOLATION LEVEL SERIALIZABLE")
                    assert one.execute("SELECT count(*) FROM n").fetchall() == [(1,)]
                for number, one in enumerate((first, second), 1):
                    one.execute(f"INSERT INTO n (id) VALUES ({number})")
                first.execute("COMMIT")
                refused(lambda: second.execute("COMMIT"), "conflict")


@probe
def concurrent_writers():
    db = graph("CREATE n:0")
    with pg(db.name) as first, pg(db.name) as second:
        for number, one in enumerate((first, second), 1):
            one.execute("BEGIN")
            one.execute(f"INSERT INTO n (id) VALUES ({number})")
        second.execute("COMMIT")
        first.execute("COMMIT")
    assert len(db("SELECT * FROM n")) == 3


@probe
def durability_settings():
    for setting, told in (("every", "every transaction commit"), ("never", "never")):
        with server_with(f"{STORE}?sync={setting}") as (name, at):
            graph("CREATE n", at=at)
            assert f"Sync mode: {told}" in logs(name), logs(name)


def survives_restart(store: str) -> list:
    """What is left of one record after the server restarts."""
    command = (*ROOT, store)
    # docker restart keeps the container's files.
    with container(IMAGE, 8000, *QUIET, command=command) as (name, at):
        wait_until(lambda: http(at, "/health") == "")
        db = graph("CREATE n:7", at=at)
        assert db("SELECT VALUE id FROM n") == ["n:7"]
        subprocess.run(["docker", "restart", name], check=True, capture_output=True)
        db.at = published(name, 8000)
        wait_until(lambda: http(db.at, "/health") == "")
        db(f"DEFINE DATABASE IF NOT EXISTS {db.name}; DEFINE TABLE IF NOT EXISTS n")
        return db("SELECT VALUE id FROM n")


@probe
def on_disk():
    assert survives_restart(STORE) == ["n:7"]


@probe
def in_memory():
    assert survives_restart("memory") == []


@probe
def time_travel():
    with server_with(f"{STORE}?versioned=true") as (_, at):
        db = graph(*PEOPLE, at=at)
        then = db("RETURN <string> time::now()")
        db("UPDATE knows SET since = 2025")
        assert db("SELECT VALUE since FROM knows") == [2025]
        assert db(f"SELECT VALUE since FROM knows VERSION d'{then}'") == [2020]


@probe
def server():
    assert http(port, "/version") == f"surrealdb-{VERSION}"


@probe
def container_image():
    assert cli("version").startswith(VERSION)


@probe
def http_api():
    assert graph()("RETURN 40 + 2") == 42


@probe
def authentication():
    db = graph()
    wrong = Database(name=db.name, password="wrong")
    refused(lambda: wrong("RETURN 1"), "401")


@probe
def role_based_access():
    db = graph("CREATE n:1", "DEFINE USER reader ON DATABASE PASSWORD 'pw' ROLES VIEWER")
    reader = Database(name=db.name, user="reader", password="pw")
    assert reader("SELECT VALUE id FROM n") == ["n:1"]
    # A write without the right does nothing and reports no error.
    assert reader("CREATE n:2") == []
    refused(lambda: reader("DEFINE TABLE other"), "not enough permissions")
    assert db("SELECT VALUE id FROM n") == ["n:1"]


@probe
def encryption_in_transit():
    with tempfile.TemporaryDirectory() as folder:
        subprocess.run(
            ["openssl", "req", "-new", "-x509", "-days", "1", "-nodes", "-subj", "/CN=localhost",
             "-newkey", "rsa:2048", "-keyout", f"{folder}/key.pem", "-out", f"{folder}/crt.pem"],
            check=True, capture_output=True,
        )  # fmt: skip
        Path(folder).chmod(0o755)
        Path(folder, "key.pem").chmod(0o644)
        options = ("--web-crt", "/certs/crt.pem", "--web-key", "/certs/key.pem")
        mount = (*QUIET, "-v", f"{folder}:/certs:ro")
        with container(IMAGE, 8000, *mount, command=(*ROOT, *options, "memory")) as (_, at):
            # A negative port makes http() use TLS.
            wait_until(lambda: http(-at, "/version") == f"surrealdb-{VERSION}")
            refused(lambda: http(at, "/version"), *PLAIN_TEXT)


@probe
def encryption_at_rest():
    # What is written is readable as it is in the data files.
    graph("CREATE n SET secret = 'plainly-readable-marker'")
    with tempfile.TemporaryDirectory() as folder:
        copy = ["docker", "cp", f"{box}:/tmp/db", folder]
        subprocess.run(copy, check=True, capture_output=True)
        files = [path for path in Path(folder).rglob("*") if path.is_file()]
        assert any(b"plainly-readable-marker" in path.read_bytes() for path in files)


def dump(database: str) -> str:
    return cli(
        "export", "--endpoint", "http://127.0.0.1:8000", "--user", "root", "--pass", "secret",
        "--namespace", "main", "--database", database, "--log", "none", "-",
    )  # fmt: skip


@probe
def export():
    db = graph(*PEOPLE)
    text = dump(db.name)
    copy = graph()
    copy.post("/import", text)
    query = "SELECT VALUE [in.name, since, out.name] FROM knows"
    assert copy(query) == [["a", 2020, "b"]]


@probe
def online_backup():
    db = graph("DEFINE TABLE a; DEFINE TABLE b")
    stop, written = threading.Event(), [0]

    def write():
        while not stop.is_set():
            db(f"BEGIN; CREATE a:{written[0]}; CREATE b:{written[0]}; COMMIT")
            written[0] += 1

    writer = threading.Thread(target=write)
    writer.start()
    try:
        wait_until(lambda: written[0] > 20)
        before = written[0]
        text = dump(db.name)
        wait_until(lambda: written[0] > before)
    finally:
        stop.set()
        writer.join()
    # Both halves of every transaction are in the backup, or neither.
    copied = [text.count(f"id: {table}:") for table in ("a", "b")]
    assert copied[0] == copied[1] >= before, copied


@probe
def change_stream():
    db = graph("DEFINE TABLE t CHANGEFEED 1h", "CREATE t:1")
    changes = str(db("SHOW CHANGES FOR TABLE t SINCE 0"))
    assert "'update': {'id': 't:1'}" in changes, changes


@probe
def metrics():
    graph("CREATE n")
    text = http(port, "/metrics")
    assert f'build_version="{VERSION}"' in text and "surrealdb_process_memory_bytes" in text


@probe
def slow_query_log():
    with server_with("memory", "--slow-log-threshold", "1ms") as (name, at):
        db = graph(at=at)
        db("RETURN array::len((<array> 1..300000).filter(|$slow_one| $slow_one % 7 = 0))")
        wait_until(lambda: "slow" in logs(name).lower() and "slow_one" in logs(name))


@probe
def command_line():
    options = ("--endpoint", "http://127.0.0.1:8000", "--user", "root", "--pass", "secret")
    out = cli("sql", *options, "--hide-welcome", "--json", send="RETURN 40 + 2;\n")
    assert "42" in out, out


if __name__ == "__main__":
    options = ("--postgres-bind", "0.0.0.0:5432")
    ports = ("-p", "127.0.0.1::5432")
    with server_with(STORE, *options, docker=ports) as (box, port):
        pg_port = published(box, 5432)
        main("SurrealDB", VERSION)
