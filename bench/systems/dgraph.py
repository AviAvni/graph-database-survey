# The script block also pins protobuf: pydgraph accepts older releases, but its generated code
# needs 6.31 or later.

# /// script
# requires-python = ">=3.12"
# dependencies = ["pydgraph==25.2.0", "protobuf==6.33.6"]
# ///
"""Dgraph, with its queries written in DQL."""

import csv
import gzip
import json
import urllib.request
from contextlib import contextmanager

import pydgraph

from bench.system import (
    Client,
    Retry,
    System,
    container,
    docker,
    in_parts,
    port_of,
    size_inside,
)
from probes.common import wait_until

SCHEMA = """
id: int @index(int) .
name: string .
age: int .
city: string .
knows: [uid] .

type Person {
  id
  name
  age
  city
  knows
}
"""
PEOPLE = """{
  var(func: type(Person)) { a as age }
  people(func: type(Person)) { count(uid) }
  ages() { sum(val(a)) }
}"""
# A variable of a property on an edge holds, per person reached, the sum over the edges to them.
# For everybody at once, that needs more than 4 GB on the large graph.
KNOWS = """query q($low: int, $last: int) {
  var(func: between(id, $low, $last)) { c as count(knows)  knows @facets(s as since) }
  relationships() { sum(val(c)) }
  years() { sum(val(s)) }
}"""
LOOKUP = "query q($id: int) { q(func: eq(id, $id)) { name age city } }"
# One nested block per step. uid() of several variables takes each person once.
WITHIN = {
    steps: """query q($id: int) {{
  var(func: eq(id, $id)) {{ {blocks} }}
  found(func: uid({names})) @filter(NOT eq(id, $id)) {{ i as id }}
  count(func: uid(i)) {{ count(uid) }}
  total() {{ sum(val(i)) }}
}}""".format(
        blocks=[
            "a as knows",
            "a as knows { b as knows }",
            "a as knows { b as knows { c as knows } }",
        ][steps - 1],
        names=", ".join("abc"[:steps]),
    )
    for steps in (1, 2, 3)
}
BY_CITY = """query q($low: int, $high: int) {
  q(func: type(Person)) @filter(ge(age, $low) AND lt(age, $high)) @groupby(city) {
    count(uid)
    sum(age)
  }
}"""
# The weight of a path without edge weights is its number of steps.
DISTANCE = """query q($source: int, $target: int) {
  a as var(func: eq(id, $source))
  b as var(func: eq(id, $target))
  shortest(from: uid(a), to: uid(b)) { knows }
}"""
# The setting ef is how many candidates the lowest layer of the index keeps for this search.
NEAREST = """query q($v: float32vector) {{
  q(func: similar_to(vector, 10, $v, ef: {width})) {{ id }}
}}"""
# The same search, then whom the found ones know, in one request.
NEAREST_KNOWN = """query q($v: float32vector) {{
  q(func: similar_to(vector, 10, $v, ef: {width})) {{ id  f as knows }}
  var(func: uid(f)) {{ i as id }}
  count(func: uid(i)) {{ count(uid) }}
  total() {{ sum(val(i)) }}
}}"""
# Cosine similarity without the length of the question, which is the same for everybody.
KNOWN_NEAREST = """query q($id: int, $v: float32vector) {
  var(func: eq(id, $id)) { a as knows { b as knows } }
  var(func: uid(a, b)) @filter(NOT eq(id, $id)) {
    w as vector
    s as math(dot(w, $v) / sqrt(dot(w, w)))
  }
  q(func: uid(s), orderdesc: val(s), first: 10) { id }
}"""

# By default the server's cache may take 4,096 MB, which is all the memory that it gets here.
CACHE = 1024
# A query may read 1,000,000 relationships by default. Shortest paths of the large graph read more.
EDGES = 100_000_000


class Session(Client):
    def __init__(self, address: str):
        self.stub = pydgraph.DgraphClientStub(address)
        self.client = pydgraph.DgraphClient(self.stub)

    def ask(self, query: str, **parameters) -> dict:
        variables = {f"${name}": str(value) for name, value in parameters.items()} or None
        reply = self.client.txn(read_only=True).query(query, variables=variables)
        return json.loads(reply.json)

    def totals(self):
        def values(query: str, *blocks: str, **variables: int) -> list[int]:
            found = self.ask(query, **variables)
            # A sum of nothing may be left out.
            return [next(iter(found.get(b, [{}])[0].values()), None) or 0 for b in blocks]

        def knows(low: int, high: int) -> list[int]:
            return values(KNOWS, "relationships", "years", low=low, last=high - 1)

        people = values(PEOPLE, "people", "ages")
        return [*people, *in_parts(people[0], knows)]

    def lookup(self, id):
        [row] = self.ask(LOOKUP, id=id)["q"]
        return [row["name"], row["age"], row["city"]]

    def within(self, id, steps):
        found = self.ask(WITHIN[steps], id=id)
        [counted] = found["count"]
        total = found.get("total", [{}])[0].get("sum(val(i))") or 0  # none reached
        return [counted["count"], total]

    def by_city(self, low, high):
        found = self.ask(BY_CITY, low=low, high=high).get("q", [])
        groups = found[0]["@groupby"] if found else []
        # Groups come ordered by size, and DQL cannot order them by their key.
        return sorted([g["city"], g["count"], g["sum(age)"]] for g in groups)

    def distance(self, source, target):
        found = self.ask(DISTANCE, source=source, target=target).get("_path_")
        return found[0]["_weight_"] if found else None

    def nearest(self, vector, width):
        found = self.ask(NEAREST.format(width=width), v=json.dumps(vector))
        return [row["id"] for row in found.get("q", [])]

    def nearest_known(self, vector, width):
        found = self.ask(NEAREST_KNOWN.format(width=width), v=json.dumps(vector))
        [counted] = found["count"]
        total = found.get("total", [{}])[0].get("sum(val(i))") or 0
        return [[row["id"] for row in found.get("q", [])], counted["count"], total]

    def known_nearest(self, id, vector):
        found = self.ask(KNOWN_NEAREST, id=id, v=json.dumps(vector))
        return [row["id"] for row in found.get("q", [])]

    def add(self, rows: list[dict]) -> None:
        """One request: it looks up the friends and adds the new people."""
        friends = {row["friend"]: f"f{n}" for n, row in enumerate(rows)}
        declared = ", ".join(f"${name}: int" for name in friends.values())
        blocks = " ".join(f"{name} as var(func: eq(id, ${name}))" for name in friends.values())
        people = [
            {
                "uid": f"_:p{row['id']}",
                "dgraph.type": "Person",
                "id": row["id"],
                "name": row["name"],
                "age": row["age"],
                "city": row["city"],
                "knows": {"uid": f"uid({friends[row['friend']]})", "knows|since": row["since"]},
            }
            for row in rows
        ]
        txn = self.client.txn()
        request = txn.create_request(
            query=f"query q({declared}) {{ {blocks} }}",
            variables={f"${name}": str(friend) for friend, name in friends.items()},
            mutations=[txn.create_mutation(set_obj=people)],
            commit_now=True,
        )
        try:
            txn.do_request(request)
        except pydgraph.AbortedError as error:
            raise Retry from error

    def write_one(self, row):
        self.add([row])

    def write_many(self, rows):
        self.add(rows)

    def close(self) -> None:
        self.stub.close()


class Dgraph(System):
    name = "Dgraph"
    version = "25.5.2"
    kind = "server"
    client = "gRPC, pydgraph 25.2.0"
    loader = "dgraph bulk, run before the data server starts"
    defaults = "Commits reach the operating system but are not synced to disk before confirmation."
    sync = "option"
    synced = "--survive filesystem"
    note = (
        "DQL cannot order groups by their key, so the client sorts the cities. The server's cache "
        "may take 4 GB by default, which does not fit in the memory limit, so it is set to 1 GB. "
        "The limit on how many relationships a query may read is raised."
    )
    width = 10
    vectors = (
        "HNSW with maxLevels 3, efConstruction 150 and efSearch 90, the defaults. Without ef in a "
        "query, the lowest layer keeps as many candidates as are asked for"
    )

    def convert_vectors(self, vectors, folder):
        """Added to the files of convert(), for the bulk loader."""
        with vectors.open() as old, gzip.open(folder / "graph.rdf.gz", "at") as new:
            for id, line in enumerate(old, 1):
                new.write(f'_:p{id} <vector> "[{line.rstrip()}]" .\n')
        with (folder / "graph.schema").open("a") as schema:
            schema.write("vector: float32vector .\n")

    def add_vectors(self, vectors):
        """They were loaded with the people. The server builds the index before it answers. The one
        that the bulk loader builds finds fewer of the right people, 98% at most."""
        session = Session(self.address)
        index = 'vector: float32vector @index(hnsw(metric: "cosine")) .'
        session.client.alter(pydgraph.Operation(schema=index))
        session.close()

    def convert(self, people, knows, folder):
        """The bulk loader reads RDF, not CSV."""
        folder.chmod(0o755)
        self.files = folder
        data, schema = folder / "graph.rdf.gz", folder / "graph.schema"
        with gzip.open(data, "wt", compresslevel=1) as new:
            with people.open() as old:
                for row in csv.DictReader(old):
                    node = f"_:p{row['id']}"
                    new.write(
                        f'{node} <dgraph.type> "Person" .\n'
                        f'{node} <id> "{row["id"]}" .\n'
                        f"{node} <name> {json.dumps(row['name'], ensure_ascii=False)} .\n"
                        f'{node} <age> "{row["age"]}" .\n'
                        f"{node} <city> {json.dumps(row['city'], ensure_ascii=False)} .\n"
                    )
            with knows.open() as old:
                for row in csv.DictReader(old):
                    new.write(
                        f"_:p{row['source']} <knows> _:p{row['target']} (since={row['since']}) .\n"
                    )
        schema.write_text(SCHEMA)
        data.chmod(0o644)
        schema.chmod(0o644)
        return data, schema

    @contextmanager
    def running(self, folder, synced):
        quiet = '--telemetry "reports=false; sentry=false;"'
        survive = " --survive filesystem" if synced else ""
        # One container runs both processes: Zero coordinates, Alpha holds the data and answers.
        # The bulk loader writes Alpha's data, so Alpha starts afterwards.
        start = (
            f"dgraph zero {quiet}{survive} > /tmp/zero.log 2>&1 &"
            " until [ -e /tmp/loaded ]; do sleep 0.05; done;"
            f" exec dgraph alpha {quiet}{survive} --cache size-mb={CACHE}"
            f" --limit query-edge={EDGES} --security whitelist=172.16.0.0/12"  # Docker's addresses
            " -p /dgraph/out/0/p"
        )
        options = ["-v", f"{self.files}:/files:ro"]
        image = f"dgraph/dgraph:v{self.version}"
        command = ("sh", "-c", start)
        with container(image, *options, ports=(8080, 9080), command=command) as self.box:
            yield

    def load(self, data, schema):
        docker(
            "exec", self.box, "dgraph", "bulk", "-f", f"/files/{data.name}",
            "-s", f"/files/{schema.name}", "--zero", "localhost:5080",
            "--out", "/dgraph/out", "--tmp", "/tmp/bulk",
        )  # fmt: skip
        docker("exec", self.box, "touch", "/tmp/loaded")
        health = f"http://127.0.0.1:{port_of(self.box, 8080)}/health"
        # HTTP is asked first: a gRPC channel opened too early waits long before it tries again.
        wait_until(lambda: urllib.request.urlopen(health, timeout=10).status == 200, 180)
        self.address = f"127.0.0.1:{port_of(self.box, 9080)}"
        session = Session(self.address)
        assert session.totals()[0] > 0, "the server does not see the loaded data"
        session.close()

    def connect(self):
        return Session(self.address)

    def disk(self):
        return size_inside(self.box, "/dgraph")


SYSTEM = Dgraph
