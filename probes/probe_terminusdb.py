# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Confirms TerminusDB features by running them. Needs Docker: uv run probes/probe_terminusdb.py
Queries go over the HTTP API. The command line client runs inside the server container."""

import base64
import itertools
import json
import socket
import ssl
import subprocess
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager

from common import container, main, probe, refused, wait_until

VERSION = "12.0.9"
IMAGE = (
    f"terminusdb/terminusdb-server:v{VERSION}"
    "@sha256:f6b557e8f0d0340be80482d242510285de805fb1ce4089687277595b6969671d"
)
CLI = "/app/terminusdb/terminusdb"
names = (f"probe{i}" for i in itertools.count())
box: str  # the id of the main container
port: int


def basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


class Client:
    """A user of one server."""

    def __init__(self, at: int, user="admin", password="root"):
        self.base, self.login = f"http://127.0.0.1:{at}", basic(user, password)

    def text(self, method: str, path: str, body=None, headers: dict | None = None) -> str:
        headers = {"Content-Type": "application/json", **(headers or {})}
        if self.login:
            headers["Authorization"] = self.login
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.base + path, data, headers, method=method)
        try:
            return urllib.request.urlopen(request, timeout=90).read().decode()
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"{error.code}: {error.read().decode()}") from None

    def call(self, method: str, path: str, body=None, headers: dict | None = None):
        return json.loads(self.text(method, path, body, headers))


db: Client


# WOQL is sent as JSON-LD. A name that starts with "?" is a variable.
def node(name: str) -> dict:
    key = "variable" if name.startswith("?") else "node"
    return {"@type": "NodeValue", key: name.removeprefix("?")}


def value(of) -> dict:
    if isinstance(of, str) and of.startswith("?"):
        return {"@type": "Value", "variable": of[1:]}
    if isinstance(of, str) and (of.startswith("@schema:") or "/" in of):
        return {"@type": "Value", "node": of}
    kind = "xsd:integer" if isinstance(of, int) else "xsd:string"
    return {"@type": "Value", "data": {"@type": kind, "@value": of}}


def data(name: str) -> dict:
    return {"@type": "DataValue", "variable": name.removeprefix("?")}


def triple(subject: str, predicate: str, object_) -> dict:
    return {
        "@type": "Triple",
        "subject": node(subject),
        "predicate": node(predicate),
        "object": value(object_),
    }


def every(*parts: dict) -> dict:
    return {"@type": "And", "and": list(parts)}


def insert(document: dict) -> dict:
    fields = [
        {"@type": "FieldValuePair", "field": key, "value": value(one)}
        for key, one in document.items()
    ]
    dictionary = {"@type": "DictionaryTemplate", "data": fields}
    return {
        "@type": "InsertDocument",
        "document": {"@type": "Value", "dictionary": dictionary},
        "identifier": node("?new"),
    }


def count(template: str, query: dict, into: str) -> dict:
    return {"@type": "Count", "query": query, "count": data(into)}


def plain(found):
    """A typed literal as its value, and a list of them as a list of values."""
    if isinstance(found, dict):
        return found.get("@value", found)
    return [plain(one) for one in found] if isinstance(found, list) else found


SCHEMA = [
    {
        "@type": "Class",
        "@id": "Person",
        "@key": {"@type": "Lexical", "@fields": ["name"]},
        "name": "xsd:string",
        "age": {"@type": "Optional", "@class": "xsd:integer"},
        "knows": {"@type": "Set", "@class": "Person"},
    }
]


class Database:
    def __init__(self, client: Client | None = None, schema: list | None = None):
        self.client = client or db
        self.name = next(names)
        self.path = f"admin/{self.name}"
        self.branch = f"{self.path}/local/branch/main"
        self.client.call("POST", f"/api/db/{self.path}", {"label": self.name, "comment": "probe"})
        self.define(*(SCHEMA if schema is None else schema))

    def send(self, method: str, query: str, body=None, path: str | None = None, **headers):
        url = f"/api/document/{path or self.path}?{query}"
        return self.client.call(method, url, body, headers)

    def define(self, *classes: dict) -> None:
        if classes:
            self.send("POST", "graph_type=schema&author=probe&message=schema", list(classes))

    def insert(self, *documents: dict, path: str | None = None, author: str = "probe"):
        query = f"author={author}&message=insert"
        return self.send("POST", query, list(documents), path)

    def get(self, query: str = "type=Person", path: str | None = None) -> list:
        return self.send("GET", f"{query}&as_list=true", path=path)

    def people(self, path: str | None = None) -> list[str]:
        return sorted(one["name"] for one in self.get(path=path))

    def woql(self, query: dict, path: str | None = None) -> dict:
        body = {"query": query, "commit_info": {"author": "probe", "message": "woql"}}
        return self.client.call("POST", f"/api/woql/{path or self.path}", body)

    def rows(self, query: dict, path: str | None = None) -> list[dict]:
        found = self.woql(query, path)["bindings"]
        return [{name: plain(one) for name, one in row.items()} for row in found]

    def graphql(self, query: str) -> dict:
        answer = self.client.call("POST", f"/api/graphql/{self.path}", {"query": query})
        assert "errors" not in answer, answer["errors"]
        return answer["data"]

    def log(self, path: str | None = None) -> list:
        return self.client.call("GET", f"/api/log/{path or self.path}")

    def fork(self, branch: str) -> str:
        """Creates a branch from main and gives its path."""
        path = f"{self.path}/local/branch/{branch}"
        self.client.call("POST", f"/api/branch/{path}", {"origin": self.branch})
        return path


def person(name: str, *knows: str, **more) -> dict:
    return {"@type": "Person", "name": name, "knows": [f"Person/{n}" for n in knows], **more}


def chain(length: int) -> Database:
    """p1 knows p2, who knows p3, and so on."""
    new = Database()
    people = [person(f"p{n}", *[f"p{n + 1}"] * (n < length)) for n in range(1, length + 1)]
    new.insert(*people)
    return new


def run(*command: str, name: str | None = None) -> str:
    """Runs a command inside a container."""
    done = subprocess.run(
        ["docker", "exec", name or box, *command], capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stderr + done.stdout
    return done.stdout


def published(name: str) -> int:
    listing = ["docker", "port", name, "6363"]
    found = subprocess.run(listing, check=True, capture_output=True, text=True).stdout
    return int(found.split()[0].rsplit(":", 1)[1])


def up(at: int) -> None:
    wait_until(lambda: Client(at).call("GET", "/api/info"), 60)


@contextmanager
def volume():
    """Files that outlive a container. The server owns them, so Docker has to delete them."""
    made = subprocess.run(
        ["docker", "volume", "create"], check=True, capture_output=True, text=True
    )
    name = made.stdout.strip()
    try:
        yield name
    finally:
        subprocess.run(["docker", "volume", "rm", name], check=True, capture_output=True)


@contextmanager
def serving(*options: str, command: tuple[str, ...] = ()):
    with container(IMAGE, 6363, *options, command=command) as (name, at):
        up(at)
        yield name, at


@probe
def property_graph():
    g = chain(2)
    links = g.rows(triple("?from", "knows", "?to"))
    assert links == [{"from": "Person/p1", "to": "Person/p2"}]
    # A link is one triple. It has no record of its own to hold properties.
    weighted = {"@id": "Person/p2", "since": 2020}
    refused(
        lambda: g.insert(person("p3") | {"knows": [weighted]}),
        "schema_check_failure",
        "error",
    )


@probe
def rdf():
    g = chain(2)
    turtle = g.client.call("GET", f"/api/triples/{g.branch}/instance")
    assert "@prefix" in turtle and "knows" in turtle
    refused(lambda: g.client.call("POST", f"/api/sparql/{g.path}", {}), "404")


@probe
def typed_schema():
    g = Database()
    refused(lambda: g.insert(person("a", age="old")), "could_not_interpret_as_type")
    refused(lambda: g.insert(person("a", colour="red")), "not_allowed", "unknown", "schema_check")
    assert g.people() == []


@probe
def constraints():
    g = Database()
    g.insert(person("a"))
    refused(lambda: g.insert(person("a")), "DocumentIdAlreadyExists", "already")
    refused(lambda: g.insert({"@type": "Person", "age": 3}), "name")
    g.define(
        {
            "@type": "Class",
            "@id": "Team",
            "members": {"@type": "Set", "@class": "Person", "@min_cardinality": 2},
        }
    )
    refused(lambda: g.insert({"@type": "Team", "members": ["Person/a"]}), "cardinality")


@probe
def nested_values():
    g = Database(
        schema=[
            {"@type": "Class", "@id": "Address", "@subdocument": [], "@key": {"@type": "Random"},
             "city": "xsd:string"},
            {"@type": "Class", "@id": "Bag", "tags": {"@type": "List", "@class": "xsd:string"},
             "home": "Address", "extra": "sys:JSON"},
        ]
    )  # fmt: skip
    extra = {"a": [1, {"b": "c"}]}
    home = {"@type": "Address", "city": "Oslo"}
    g.insert({"@type": "Bag", "tags": ["y", "x", "y"], "home": home, "extra": extra})
    [bag] = g.get("type=Bag")
    assert (
        bag["tags"] == ["y", "x", "y"] and bag["home"]["city"] == "Oslo" and bag["extra"] == extra
    )


@probe
def temporal_spatial():
    g = Database(
        schema=[
            {
                "@type": "Class",
                "@id": "Event",
                "at": "xsd:dateTime",
                "place": "xdd:coordinate",
            }
        ]
    )
    event = {"@type": "Event", "at": "2026-12-27T10:00:00Z", "place": "[10.7,59.9]"}
    g.insert(event)
    [stored] = g.get("type=Event")
    assert stored["at"] == "2026-12-27T10:00:00Z"
    refused(lambda: g.insert(event | {"at": "yesterday"}), "could_not_interpret_as_type")
    # A coordinate is checked, and then not stored, although the schema requires it.
    refused(lambda: g.insert(event | {"place": "here"}), "could_not_interpret_as_type")
    assert "place" not in stored
    assert g.woql(triple("?event", "place", "?where"))["bindings"] == []


@probe
def opencypher():
    g = chain(2)
    refused(lambda: g.client.call("POST", f"/api/cypher/{g.path}", {"query": "MATCH (n)"}), "404")
    refused(lambda: g.woql("MATCH (n) RETURN n"), "error")


@probe
def gql():
    g = chain(2)
    refused(lambda: g.client.call("POST", f"/api/gql/{g.path}", {"query": "MATCH (n)"}), "404")
    refused(lambda: g.woql("MATCH (n) RETURN n"), "error")


@probe
def other_languages():
    g = chain(2)
    assert g.rows(triple("Person/p1", "knows", "?who")) == [{"who": "Person/p2"}]
    assert g.graphql('{ Person(filter: {name: {eq: "p1"}}) { knows { name } } }') == {
        "Person": [{"knows": [{"name": "p2"}]}]
    }


def path(start: str, pattern: dict, end: str = "?end", trail: str | None = None) -> dict:
    query = {"@type": "Path", "subject": node(start), "pattern": pattern, "object": value(end)}
    return query | ({"path": value(trail)} if trail else {})


HOP = {"@type": "PathPredicate", "predicate": "knows"}


@probe
def variable_length_paths():
    g = chain(6)
    some = {"@type": "PathTimes", "from": 2, "to": 4, "times": HOP}
    ends = sorted(row["end"] for row in g.rows(path("Person/p1", some)))
    assert ends == ["Person/p3", "Person/p4", "Person/p5"]
    assert len(g.rows(path("Person/p1", {"@type": "PathPlus", "plus": HOP}))) == 5


@probe
def shortest_paths():
    g = Database()
    # Two ways from a to d. The longer one is through b and c.
    g.insert(person("a", "b", "d"), person("b", "c"), person("c", "d"), person("d"), person("e"))
    many = {"@type": "PathPlus", "plus": HOP}
    found = every(
        path("Person/a", many, "Person/d", "?trail"),
        {"@type": "Length", "list": data("?trail"), "length": data("?hops")},
    )
    # All paths are found and then sorted: there is no operator that finds only the shortest.
    assert sorted(row["hops"] for row in g.rows(found)) == [1, 3]
    ordering = {"@type": "OrderTemplate", "variable": "hops", "order": "asc"}
    ordered = {"@type": "OrderBy", "ordering": [ordering], "query": found}
    first = g.rows({"@type": "Limit", "limit": 1, "query": ordered})
    assert [row["hops"] for row in first] == [1]
    shortest = {"@type": "PathShortest", "shortest": many}
    refused(lambda: g.rows(path("Person/a", shortest, "Person/d")), "error")


@probe
def graph_algorithms():
    g = chain(2)
    for name in ("PageRank", "ConnectedComponents", "Louvain"):
        query = {"@type": name, "result": value("?x")}
        refused(lambda query=query: g.woql(query), "error")


@probe
def full_text_index():
    g = Database(schema=[{"@type": "Class", "@id": "Note", "text": "xsd:string"}])
    texts = ["the red fox", "a fox, a fox and a fox", "red wine", "foxes"]
    g.insert(*[{"@type": "Note", "text": text} for text in texts])

    def matching(how: str) -> list[str]:
        found = g.graphql(f"{{ Note(filter: {{text: {{{how}}}}}) {{ text }} }}")
        return sorted(one["text"] for one in found["Note"])

    # Terms are found as parts of words, and a term written in capitals finds nothing.
    assert matching('allOfTerms: ["fox", "red"]') == ["the red fox"]
    assert matching('allOfTerms: ["FOX"]') == []
    assert matching('anyOfTerms: ["fo", "wine"]') == sorted(texts)
    refused(lambda: g.graphql("{ Note(orderBy: {_score: DESC}) { text } }"), "Note_Ordering")


@probe
def in_memory():
    with serving(command=(CLI, "serve", "--memory", "root")) as (name, at):
        g = Database(Client(at))
        g.insert(person("a"))
        assert g.people() == ["a"]
        stored = run("find", "/app/terminusdb/storage", "-type", "f", name=name)
        assert stored == "", stored


@probe
def time_travel():
    g = Database()
    g.insert(person("a", age=1))
    then = g.log()[0]["identifier"]
    g.send("PUT", "author=probe&message=change", person("a", age=2) | {"@id": "Person/a"})
    assert g.get()[0]["age"] == 2
    old = f"{g.path}/local/commit/{then}"
    assert g.get(path=old)[0]["age"] == 1
    assert g.rows(triple("Person/a", "age", "?age"), old) == [{"age": 1}]


def stored() -> int:
    return int(run("du", "-sb", "/app/terminusdb/storage").split()[0])


@probe
def branching():
    g = Database()
    g.insert(*[person(f"p{n}") for n in range(2000)])
    size = stored()
    dev = g.fork("dev")
    added = stored() - size
    assert added < size / 10, (added, size)  # a branch does not copy the data
    g.insert(person("on-dev"), path=dev)
    g.insert(person("on-main"))
    assert "on-dev" in g.people(dev) and "on-dev" not in g.people()
    assert "on-main" not in g.people(dev) and len(g.people(dev)) == 2001


@probe
def property_indexes():
    g = Database()
    g.insert(*[person(f"p{n}", age=n) for n in range(1, 8)])
    # A range is read from the values in order, without anyone having made an index.
    ages = {"@type": "TripleSlice", "subject": node("?who"), "predicate": node("age")}
    ages |= {"object": value("?age"), "low": value(3), "high": value(6)}
    assert sorted(row["age"] for row in g.rows(ages)) == [3, 4, 5]
    refused(lambda: g.client.call("POST", f"/api/index_property/{g.path}", {}), "404")


@probe
def acid():
    g = Database()
    # Two documents in one request, the second against the schema: neither is stored.
    refused(lambda: g.insert(person("a"), person("b", age="old")), "could_not_interpret_as_type")
    assert g.people() == []
    bad = every(
        insert({"@type": "@schema:Person", "name": "c"}),
        insert({"@type": "@schema:Person", "name": "d", "age": "old"}),
    )
    refused(lambda: g.woql(bad), "casting", "could_not_interpret", "schema_check")
    assert g.people() == []
    # A confirmed commit is still there after the server is killed.
    with volume() as kept_in:
        storage = ("-v", f"{kept_in}:/app/terminusdb/storage")
        with serving(*storage) as (name, at):
            kept = Database(Client(at))
            kept.insert(person("a"), person("b"))
            subprocess.run(["docker", "kill", name], check=True, capture_output=True)
        with serving(*storage) as (_, at):
            kept.client = Client(at)
            assert kept.people() == ["a", "b"]


def writing(g: Database, writers: int, each: int) -> list[int]:
    """Writes from several threads at once. Gives how often each write had to be run again."""
    retries, errors = [], []

    def write(who: int):
        try:
            for number in range(each):
                left = insert({"@type": "@schema:Left", "tag": f"{who}-{number}"})
                right = insert({"@type": "@schema:Right", "tag": f"{who}-{number}"})
                right["identifier"] = node("?other")
                retries.append(g.woql(every(left, right))["transaction_retry_count"])
        except Exception as error:
            errors.append(error)

    threads = [threading.Thread(target=write, args=(n,)) for n in range(writers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors, errors[0]
    return retries


PAIRS = [
    {"@type": "Class", "@id": name, "@key": {"@type": "Random"}, "tag": "xsd:string"}
    for name in ("Left", "Right")
]


def sides(g: Database) -> tuple[int, int]:
    query = every(
        count("left", triple("?l", "rdf:type", "@schema:Left"), "left"),
        count("right", triple("?r", "rdf:type", "@schema:Right"), "right"),
    )
    [row] = g.rows(query)
    return row["left"], row["right"]


@probe
def isolation_level():
    g = Database(schema=PAIRS)
    seen, done = [], threading.Event()

    def read():
        while not done.is_set():
            seen.append(sides(g))

    reader = threading.Thread(target=read)
    reader.start()
    try:
        writing(g, 2, 10)
    finally:
        done.set()
        reader.join()
    # Each read sees whole commits only: never a left without its right.
    assert len({left for left, _ in seen}) > 1 and all(a == b for a, b in seen), seen
    assert sides(g) == (20, 20)


@probe
def concurrent_writers():
    g = Database(schema=PAIRS)
    retries = writing(g, 4, 8)
    # Every write succeeds, and some were run again because another commit got in first.
    assert sides(g) == (32, 32) and max(retries) > 0, retries


@probe
def server():
    info = db.call("GET", "/api/info")["api:info"]
    assert info["terminusdb"]["version"] == VERSION


@probe
def container_image():
    assert db.call("GET", "/api/info")  # every probe here runs in the published image


@probe
def http_api():
    g = chain(2)
    assert g.rows(triple("?a", "knows", "?b")) == [{"a": "Person/p1", "b": "Person/p2"}]


@probe
def authentication():
    refused(lambda: Client(port, password="wrong").call("GET", "/api/db"), "401")
    anonymous = Client(port)
    anonymous.login = ""
    g = chain(2)
    refused(lambda: anonymous.call("GET", f"/api/document/{g.path}?type=Person"), "401", "403")


@probe
def role_based_access():
    g, other = chain(2), chain(2)
    db.call("POST", "/api/users", {"name": "bob", "password": "pw"})
    grant = {
        "operation": "grant",
        "scope_type": "database",
        "scope": g.path,
        "user": "bob",
        "roles": ["Consumer Role"],
    }
    db.call("POST", "/api/capabilities", grant)
    bob = Client(port, "bob", "pw")
    assert len(bob.call("GET", f"/api/document/{g.path}?type=Person&as_list=true")) == 2
    refused(
        lambda: bob.call("POST", f"/api/document/{g.path}?author=bob&message=x", [person("c")]),
        "403",
    )
    refused(lambda: bob.call("GET", f"/api/document/{other.path}?type=Person"), "403")


@probe
def encryption_in_transit():
    def handshake():
        with socket.create_connection(("127.0.0.1", port), timeout=10) as plain_socket:
            ssl._create_unverified_context().wrap_socket(plain_socket).close()

    refused(handshake, "SSL", "ConnectionReset")
    assert "ssl" not in run(CLI, "help", "serve").lower()


@probe
def audit_log():
    g = Database()
    db.call("POST", "/api/users", {"name": "carol", "password": "pw"})
    grant = {
        "operation": "grant",
        "scope_type": "database",
        "scope": g.path,
        "user": "carol",
        "roles": ["Admin Role"],
    }
    db.call("POST", "/api/capabilities", grant)
    theirs = Client(port, "carol", "pw")
    url = f"/api/document/{g.path}?author=someone-else&message=add"
    theirs.call("POST", url, [person("a")])
    newest = g.log()[0]
    # The commit records the time, the message, the author that the client names,
    # and the user who was signed in.
    assert newest["author"] == "someone-else" and newest["message"] == "add"
    assert newest["timestamp"] and newest["user"].endswith("/User/carol")


@probe
def command_line():
    g = chain(2)
    assert g.path in run(CLI, "db", "list")
    found = run(CLI, "query", g.path, "t('Person/p1', knows, v(who))", "--json")
    assert "Person/p2" in found


@probe
def visual_interface():
    # The dashboard is gone. A GraphiQL page for the user's own database is served.
    page = db.text("GET", "/dashboard/")
    assert "Discontinued" in page
    g = chain(2)
    assert "graphiql" in db.text("GET", f"/graphiql/{g.path}").lower()


@probe
def bulk_import():
    g = chain(2)
    turtle = g.client.call("GET", f"/api/triples/{g.branch}/instance")
    copy = Database()
    loading = subprocess.run(
        ["docker", "exec", "-i", box, "sh", "-c", "cat > /tmp/load.ttl"],
        input=turtle,
        text=True,
        capture_output=True,
    )
    assert loading.returncode == 0, loading.stderr
    run(CLI, "triples", "load", f"{copy.branch}/instance", "/tmp/load.ttl")
    assert copy.people() == ["p1", "p2"]


@probe
def export():
    g = chain(3)
    turtle = run(CLI, "triples", "dump", f"{g.branch}/instance")
    assert "@prefix" in turtle and all(f"Person/p{n}" in turtle for n in (1, 2, 3))


@probe
def online_backup():
    g = Database(schema=PAIRS)
    writing(g, 1, 100)
    stop, written = threading.Event(), [0]

    def write():
        while not stop.is_set():
            writing(g, 1, 1)
            written[0] += 1

    writer = threading.Thread(target=write)
    writer.start()
    failed = 0
    try:
        wait_until(lambda: written[0] > 2)
        for number in range(5):
            path = f"/tmp/backup{number}.bundle"
            # Some tries never finish, so each is stopped after 20 seconds.
            command = ["docker", "exec", box, "timeout", "-s", "KILL", "20", CLI]
            command += ["bundle", g.path, "--output", path]
            done = subprocess.run(command, capture_output=True, text=True, timeout=60)
            if "Bundle successful" not in done.stdout:
                # Either it was still running, or it printed its help and ended with success.
                helped = "terminusdb bundle DATABASE_SPEC" in done.stdout
                assert done.returncode == 137 or (done.returncode == 0 and helped), done
                failed += 1
    finally:
        stop.set()
        writer.join()
    assert failed > 0, "every backup was made while writes continued"
    # The documentation writes `db bundle`, which is not a command: it lists the subcommands.
    assert "subcommand is one of" in run(CLI, "db", "bundle", g.path)
    # With no writes going on, the same command makes a backup that restores.
    run(CLI, "bundle", g.path, "--output", "/tmp/quiet.bundle")
    copy = Database(schema=[])
    run(CLI, "unbundle", copy.path, "/tmp/quiet.bundle")
    assert sides(copy) == (100 + written[0], 100 + written[0])


@probe
def metrics():
    refused(lambda: db.call("GET", "/api/metrics"), "404")


@probe
def change_stream():
    plugin = """:- module('plugins/note_commits', []).
:- multifile plugins:post_commit_hook/2.
plugins:post_commit_hook(_, _) :-
    setup_call_cleanup(open('/tmp/commits', append, S), writeln(S, commit), close(S)).
"""
    with tempfile.NamedTemporaryFile("w", suffix=".pl") as file:
        file.write(plugin)
        file.flush()
        mount = ("-v", f"{file.name}:/plugins/note_commits.pl:ro")
        with serving(*mount) as (name, at):
            g = Database(Client(at))
            before = run("sh", "-c", "wc -l < /tmp/commits", name=name)
            g.insert(person("a"))
            after = run("sh", "-c", "wc -l < /tmp/commits", name=name)
            assert int(after) > int(before)
            subscribe = {"query": "subscription { Person_added { name } }"}
            refused(
                lambda: g.graphql(subscribe["query"]),
                "subscription",
                "Schema is not configured",
            )


@contextmanager
def network():
    command = ["docker", "network", "create", f"probe-terminusdb-{free_name()}"]
    made = subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()
    try:
        yield made
    finally:
        subprocess.run(["docker", "network", "rm", made], capture_output=True)


def free_name() -> str:
    return next(tempfile._get_candidate_names())


@probe
def read_replicas():
    with network() as net:
        options = ("--network", net)
        with serving(*options) as (first, at), serving(*options) as (_, other):
            g = Database(Client(at))
            g.insert(person("a"))
            host = first[:12]
            remote = {"Authorization-Remote": basic("admin", "root")}
            body = {"remote_url": f"http://{host}:6363/{g.path}", "label": "c", "comment": "c"}
            Client(other).call("POST", "/api/clone/admin/copy", body, remote)
            copy = "admin/copy"
            read = f"/api/document/{copy}?type=Person&as_list=true"
            assert len(Client(other).call("GET", read)) == 1
            g.insert(person("b"))
            # Nothing arrives until the copy asks for it.
            assert len(Client(other).call("GET", read)) == 1
            pull = {"remote": "origin", "remote_branch": "main", "author": "p", "message": "p"}
            Client(other).call("POST", f"/api/pull/{copy}/local/branch/main", pull, remote)
            assert len(Client(other).call("GET", read)) == 2


if __name__ == "__main__":
    with serving() as (box, port):
        db = Client(port)
        main("TerminusDB", VERSION)
