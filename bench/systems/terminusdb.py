# /// script
# requires-python = ">=3.12"
# dependencies = ["requests==2.32.5"]
# ///
"""TerminusDB. People and what joins them are documents. A relationship has a year, so it is a
small document inside the person it starts from, which names the other person. A path goes through
both."""

import csv
import json
from contextlib import contextmanager
from urllib.parse import quote

import requests

from bench.system import (
    WHOLE,
    Client,
    Retry,
    System,
    container,
    docker,
    in_parts,
    in_portions,
    port_of,
    size_inside,
)
from probes.common import wait_until

IMAGE = (
    "terminusdb/terminusdb-server:v12.0.9"
    "@sha256:f6b557e8f0d0340be80482d242510285de805fb1ce4089687277595b6969671d"
)
LOGIN = ("admin", "root")
DATA = "terminusdb:///data/"
SCHEMA = [
    {"@type": "@context", "@base": DATA, "@schema": "terminusdb:///schema#"},
    {
        "@type": "Class",
        "@id": "Person",
        "@key": {"@type": "Lexical", "@fields": ["id"]},
        "id": "xsd:integer",
        "name": "xsd:string",
        "age": "xsd:integer",
        "city": "xsd:string",
        "knows": {"@type": "Set", "@class": "Knows"},
    },
    {
        "@type": "Class",
        "@id": "Knows",
        "@subdocument": [],
        "@key": {"@type": "Lexical", "@fields": ["friend"]},
        "friend": "Person",
        "since": "xsd:integer",
    },
]
PREFIXES = """@prefix s: <terminusdb:///schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
"""

LOOKUP = "query($id: ID!) { Person(id: $id) { name age city } }"
# The second number of steps is not included, so {1,4} means one to three.
WITHIN = """query($id: ID!, $path: String!) {
  Person(id: $id) { _path_to_Person(path: $path) { id } }
}"""
REACHES = """query($id: ID!, $path: String!, $target: BigInt!) {
  Person(id: $id) { _path_to_Person(path: $path, filter: {id: {eq: $target}}, limit: 1) { id } }
}"""
MOST_STEPS = 16


def steps(most: int) -> str:
    return f"(knows>,friend>){{1,{most + 1}}}"


def person(id: int | str) -> str:
    return f"{DATA}Person/{id}"


# The parts of a WOQL query, as the JSON that the server takes.
def variable(name: str) -> dict:
    return {"@type": "DataValue", "variable": name}


def number(value: int) -> dict:
    return {"@type": "DataValue", "data": {"@type": "xsd:integer", "@value": value}}


def both(*queries: dict) -> dict:
    return {"@type": "And", "and": list(queries)}


def triple(subject: str, predicate: str, value: str) -> dict:
    return {
        "@type": "Triple",
        "subject": {"@type": "NodeValue", "variable": subject},
        "predicate": {"@type": "NodeValue", "node": predicate},
        "object": {"@type": "Value", "variable": value},
    }


def between(name: str, low: int, high: int) -> tuple[dict, dict]:
    """low <= name < high"""
    return (
        {"@type": "Greater", "left": variable(name), "right": number(low - 1)},
        {"@type": "Less", "left": variable(name), "right": number(high)},
    )


def sums(value: str, query: dict, *by: str) -> dict:
    """How many values there are in each group, and their sum."""
    grouped = {
        "@type": "GroupBy",
        "group_by": list(by),
        "template": [value],
        "grouped": variable("all"),
        "query": query,
    }
    count = {"@type": "Length", "list": variable("all"), "length": variable("count")}
    total = {"@type": "Sum", "list": variable("all"), "result": variable("sum")}
    names = [*by, "count", "sum"]
    return {"@type": "Select", "variables": names, "query": both(grouped, count, total)}


class Graph(Client):
    def __init__(self, url: str):
        self.url = url
        self.http = requests.Session()
        self.http.auth = LOGIN

    def send(self, method: str, path: str, **options):
        reply = self.http.request(method, f"{self.url}/api/{path}", timeout=1300, **options)
        if "Transaction retry count exceeded" in reply.text[:2000]:
            raise Retry(reply.text)
        if not reply.ok:
            raise RuntimeError(f"{reply.status_code} {reply.text[:600]}")
        return reply.json()

    def graphql(self, query: str, **variables) -> dict:
        """What is asked about one person."""
        body = {"query": query, "variables": variables}
        reply = self.send("POST", "graphql/admin/people", json=body)
        if "errors" in reply:
            raise RuntimeError(str(reply["errors"])[:600])
        [found] = reply["data"]["Person"]
        return found

    def woql(self, query: dict) -> list[list]:
        reply = self.send("POST", "woql/admin/people", json={"query": query})
        names = reply["api:variable_names"]
        return [[row[name]["@value"] for name in names] for row in reply["bindings"]]

    def totals(self):
        [people] = self.woql(sums("age", triple("p", "age", "age")))
        if people[0] < WHOLE:
            [knows] = self.woql(sums("since", triple("k", "since", "since")))
        else:
            knows = in_parts(people[0], self.knows_of)
        return [*people, *knows]

    def knows_of(self, low: int, high: int) -> list[int]:
        whose = both(triple("p", "id", "id"), *between("id", low, high))
        paths = both(whose, triple("p", "knows", "k"), triple("k", "since", "since"))
        found = self.woql(sums("since", paths))
        return found[0] if found else [0, 0]

    def lookup(self, id):
        row = self.graphql(LOOKUP, id=person(id))
        return [row["name"], row["age"], row["city"]]

    def within(self, id, most):
        # A path visits nobody twice, so the person is not among the people it finds.
        found = self.graphql(WITHIN, id=person(id), path=steps(most))["_path_to_Person"]
        return [len(found), sum(other["id"] for other in found)]

    def by_city(self, low, high):
        people = both(triple("p", "age", "age"), *between("age", low, high))
        return sorted(self.woql(sums("age", both(people, triple("p", "city", "city")), "city")))

    def distance(self, source, target):
        # The answer says whether there is such a path, but not how long it is.
        for most in range(1, MOST_STEPS + 1):
            given = {"id": person(source), "path": steps(most), "target": str(target)}
            if self.graphql(REACHES, **given)["_path_to_Person"]:
                return most
        return None

    def add(self, documents) -> None:
        about = {"author": "bench", "message": "People and whom they know"}
        self.send("POST", "document/admin/people", params=about, json=documents)

    def write_one(self, row):
        self.add(document(row))

    def write_many(self, rows):
        self.add([document(row) for row in rows])

    def close(self):
        self.http.close()


def document(row: dict) -> dict:
    knows = {"@type": "Knows", "friend": f"Person/{row['friend']}", "since": row["since"]}
    about = {name: row[name] for name in ("id", "name", "age", "city")}
    return {"@type": "Person", **about, "knows": [knows]}


def person_in_turtle(row: list[str]) -> str:
    id, name, age, city = row
    return (
        f'<{person(id)}> a s:Person ; s:id "{id}"^^xsd:integer ; s:name "{name}"^^xsd:string ; '
        f's:age "{age}"^^xsd:integer ; s:city "{city}"^^xsd:string .\n'
    )


def knows_in_turtle(row: list[str]) -> str:
    source, friend, since = row
    # The name that TerminusDB itself gives to such a document.
    link = f"{person(source)}/knows/Knows/{quote(person(friend), safe='')}"
    return (
        f"<{person(source)}> s:knows <{link}> .\n<{link}> a s:Knows ; "
        f's:friend <{person(friend)}> ; s:since "{since}"^^xsd:integer .\n'
    )


class TerminusDB(System):
    name = "TerminusDB"
    version = "12.0.9"
    kind = "server"
    client = "HTTP API with GraphQL, WOQL and JSON documents, requests 2.32.5"
    loader = "terminusdb triples load, with RDF in Turtle, 500,000 relationships at a time"
    defaults = "Every commit reaches the disk before it is confirmed."
    sync = "default"
    synced = "Every commit waits for the disk, which is fixed in the source."
    note = (
        "A relationship with a property is a document of its own inside the person it starts from. "
        "Lookups and paths use GraphQL, which visits everybody once, and the client adds up the "
        "people that it gives. GraphQL says whether there is a path, but not how long it is, so "
        "for a shortest path the client raises the limit on the steps until there is one. Sums for "
        "each city use WOQL, and the client sorts the cities. Every write is a commit with an "
        "author and a message, and all versions of the graph are kept."
    )

    def convert(self, people, knows, folder):
        folder.chmod(0o755)
        self.files = folder
        (folder / "schema.json").write_text("\n".join(map(json.dumps, SCHEMA)))
        with people.open() as source, knows.open() as links:
            next(source), next(links)
            with (folder / "graph-00.ttl").open("w") as target:
                target.write(PREFIXES)
                target.writelines(map(person_in_turtle, csv.reader(source)))
            # In one file, the large graph needs more than 4 GB. Smaller portions take longer,
            # because every one is a new layer, and merging the layers in between does not help.
            for part, rows in enumerate(in_portions(csv.reader(links), 500_000), 1):
                with (folder / f"graph-{part:02}.ttl").open("w") as target:
                    target.write(PREFIXES)
                    target.writelines(map(knows_in_turtle, rows))
        for file in folder.iterdir():
            file.chmod(0o644)
        return folder / "schema.json", folder

    @contextmanager
    def running(self, folder, synced):
        with container(IMAGE, "-v", f"{self.files}:/files:ro", ports=(6363,)) as self.box:
            self.url = f"http://127.0.0.1:{port_of(self.box, 6363)}"
            client = Graph(self.url)
            wait_until(lambda: client.send("GET", "info"), 120)
            client.close()
            yield

    def load(self, schema, folder):
        def run(*command: str) -> None:
            docker("exec", self.box, "./terminusdb", *command)

        run("db", "create", "admin/people")
        text = schema.read_text()
        run("doc", "insert", "admin/people", "-g", "schema", "--full-replace", "--data", text)
        where = "admin/people/local/branch/main/instance"
        for part in sorted(folder.glob("graph-*.ttl")):
            run("triples", "load", where, f"/files/{part.name}", "-m", "People and whom they know")

    def connect(self):
        return Graph(self.url)

    def disk(self):
        return size_inside(self.box, "/app/terminusdb/storage")


SYSTEM = TerminusDB
