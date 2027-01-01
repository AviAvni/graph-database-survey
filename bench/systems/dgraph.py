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
    Unsupported,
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

# The questions about Pokec.
PERSON = "id name age city"
ME = "var(func: eq(id, $id))"
EVERYBODY = "func: type(Person)"


def query(body: str, *names: str) -> str:
    declared = ", ".join(f"${name}: int" for name in names or ("id",))
    return f"query q({declared}) {{ {body} }}"


def reached(steps: int, adults: bool = False, details: bool = False) -> str:
    """Everybody within this many steps. The person is among them if a path returns."""
    names = "abcd"[:steps]
    blocks = ""
    for name in reversed(names):
        blocks = f"{name} as knows {{ {blocks} }}" if blocks else f"{name} as knows"
    only = " @filter(ge(age, 18))" if adults else ""
    wanted = PERSON if details else "id"
    return query(f"{ME} {{ {blocks} }} q(func: uid({', '.join(names)})){only} {{ {wanted} }}")


SHORTEST = """
  a as var(func: eq(id, $source)){only}
  b as var(func: eq(id, $target)){only}
  path as shortest(from: uid(a), to: uid(b), depth: 15) {{ knows{only} }}
  people(func: uid(path)) {{ uid id }}
"""
POKEC = {
    "person": query(f"q(func: eq(id, $id)) {{ {PERSON} }}"),
    "person_later": query(f"q({EVERYBODY}) @filter(eq(id, $id)) {{ {PERSON} }}"),
    "any_friend": query(f"q(func: eq(id, $id)) {{ knows (first: 1) {{ {PERSON} }} }}"),
    "ages": f"{{ q({EVERYBODY}) @groupby(age) {{ count(uid) }} }}",
    "ages_adults": f"{{ q({EVERYBODY}) @filter(ge(age, 18)) @groupby(age) {{ count(uid) }} }}",
    "ages_distinct": f"{{ q({EVERYBODY}) @groupby(age) {{ count(uid) }} }}",
    # Whatever has an id, as the question names no label.
    "count": "{ people(func: has(id)) { count(uid) } "
    "aged(func: has(id)) @filter(has(age)) { count(uid) } }",
    "age_range": "{ var(func: has(age)) { a as age } "
    "low() { min(val(a)) } high() { max(val(a)) } mean() { avg(val(a)) } }",
    "exact_1": query(f"{ME} {{ a as knows }} q(func: uid(a)) {{ id }}"),
    "exact_2": query(f"{ME} {{ knows {{ b as knows }} }} q(func: uid(b)) {{ id }}"),
    "exact_1_adults": query(f"{ME} {{ a as knows }} q(func: uid(a)) @filter(ge(age, 18)) {{ id }}"),
    "exact_2_adults": query(
        f"{ME} {{ knows {{ b as knows }} }} q(func: uid(b)) @filter(ge(age, 18)) {{ id }}"
    ),
    "up_to_2": reached(2),
    "up_to_2_adults": reached(2, adults=True),
    "up_to_2_details": reached(2, details=True),
    "up_to_2_adults_details": reached(2, adults=True, details=True),
    "up_to_3_adults_details": reached(3, adults=True, details=True),
    "up_to_4_adults_details": reached(4, adults=True, details=True),
    "mutual": query(
        "me as var(func: eq(id, $id)) q(func: uid(me)) { "
        "knows @filter(uid_in(knows, uid(me))) @facets(since) "
        "{ id knows @filter(uid(me)) @facets(since) { uid } } }"
    ),
    "path": query(SHORTEST.format(only=""), "source", "target"),
    "path_adults": query(SHORTEST.format(only=" @filter(ge(age, 18))"), "source", "target"),
    # Those whom the source knows, who are the target or know the target.
    "all_paths": query(
        "var(func: eq(id, $source)) { f as knows } t as var(func: eq(id, $target)) "
        "direct(func: uid(f)) @filter(uid(t)) { id } "
        "via(func: uid(f)) @filter(uid_in(knows, uid(t))) { id }",
        "source",
        "target",
    ),
}
BIG = {
    "dgraph.type": [f"L{n}" for n in range(1, 8)],
    "p1": True,
    "p2": 42,
    "p3": "A text that is somewhat longer than the other one",
    "p4": "A short text",
    "p5": 234.434,
    "p6": 11.11,
    "p7": False,
}
# What the writes need in the schema, besides what the people have.
MORE_SCHEMA = """
visits: [uid] .
calls: [uid] .
meets: [uid] .
extra: int .
p1: bool .
p2: int .
p3: string .
p4: string .
p5: float .
p6: float .
p7: bool .
"""
SUM_BIG = (
    "{ var(func: type(L1)) @filter(type(L7)) { p as p2 } "
    "big(func: type(L1)) @filter(type(L7)) { count(uid) } p2() { sum(val(p)) } }"
)
PROOFS = {
    "add_person": "{ q(func: type(Guest)) { id } }",
    "add_big": SUM_BIG,
    "add_100_big": SUM_BIG,
    "add_friend": "{ q(func: has(visits)) { id visits { id } } }",
    "add_friend_only": "{ q(func: has(calls)) { id calls { id } } }",
    "add_pattern": "{ var(func: has(meets)) { c as count(meets) } q() { sum(val(c)) } }",
    "change": "{ q(func: has(extra)) @filter(eq(extra, -1) AND type(Person)) { id } }",
    "change_any": "{ q(func: has(extra)) @filter(eq(extra, -1) AND type(Person)) { id } }",
}
TOO_MANY_STEPS = (
    "Nested blocks follow the set of people of each step, so a query cannot tell which "
    "relationships one path has already used."
)
UNSUPPORTED = {
    "exact_3": TOO_MANY_STEPS,
    "exact_4": TOO_MANY_STEPS,
    "exact_3_adults": TOO_MANY_STEPS,
    "exact_4_adults": TOO_MANY_STEPS,
    "pattern": TOO_MANY_STEPS,
    "add_empty": "A node exists only with a predicate or a relationship, so there is no empty one.",
}

# By default the server's cache may take 4,096 MB, which is all the memory that it gets here.
CACHE = 1024
# A query may read 1,000,000 relationships by default. Shortest paths of the large graph read more.
EDGES = 100_000_000


def details(person: dict) -> list:
    return [person["id"], person["name"], person["age"], person["city"]]


def shaped(id: str, found: dict, given: dict) -> list[list]:
    """The reply as rows. Blocks and lists that would be empty are left out of it."""
    rows = found.get("q", [])
    if id in ("person", "person_later") or id.endswith("_details"):
        return [details(row) for row in rows]
    if id == "any_friend":
        return [details(friend) for row in rows for friend in row.get("knows", [])]
    if id.startswith("ages"):
        groups = rows[0]["@groupby"] if rows else []
        if id == "ages_distinct":
            return [[len(groups)]]  # DQL has no count of different values
        return [[group["age"], group["count"]] for group in groups]
    if id == "count":
        return [[found["people"][0]["count"], found["aged"][0]["count"]]]
    if id == "age_range":
        values = (found[name][0] for name in ("low", "high", "mean"))
        return [[next(iter(value.values())) for value in values]]
    if id == "mutual":
        return [
            [friend["knows|since"], friend["id"], friend["knows"][0]["knows|since"]]
            for row in rows
            for friend in row.get("knows", [])
        ]
    if id.startswith("path"):
        if not found.get("_path_"):
            return []
        # The path is given by uids, one step inside the other, and the ids in a block beside it.
        ids = {person["uid"]: person["id"] for person in found["people"]}
        step, path = found["_path_"][0], []
        while step:
            path.append(ids[step["uid"]])
            step = step.get("knows")
        return [[path]]
    if id == "all_paths":
        source, target = given["source"], given["target"]
        if found.get("direct"):
            return [[[source, target]]]
        return [[[source, friend["id"], target]] for friend in found.get("via", [])]
    return [[row["id"]] for row in rows]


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

    def change(self, quads: str, query: str = "", variables: dict | None = None, cond: str = ""):
        """One request, which is one transaction. Gives the reply."""
        txn = self.client.txn()
        request = txn.create_request(
            query=query or None,
            variables=variables,
            mutations=[txn.create_mutation(set_nquads=quads, cond=cond or None)],
            commit_now=True,
        )
        try:
            return txn.do_request(request)
        except pydgraph.AbortedError as error:
            raise Retry from error

    def create(self, nodes: list[dict]):
        return self.client.txn().mutate(set_obj=nodes, commit_now=True)

    def pokec(self, id, given):
        if id in UNSUPPORTED:
            raise Unsupported(UNSUPPORTED[id])
        variables = {f"${name}": str(value) for name, value in given.items()}
        if id == "add_person":
            # The reply names the new node by its uid.
            reply = self.create([{"uid": "_:n", "dgraph.type": "Guest", "id": given["id"]}])
            assert reply.uids["n"]
            return [[given["id"]]]
        if id in ("add_big", "add_100_big"):
            self.create([{"uid": f"_:n{n}", **BIG} for n in range(100 if "100" in id else 1)])
            return []
        if id == "add_pattern":
            self.change("_:a <meets> _:b .")
            return []
        if id in ("add_friend", "add_friend_only"):
            kind = "visits" if id == "add_friend" else "calls"
            find = query(
                "a as var(func: eq(id, $source)) @filter(type(Person)) "
                "b as var(func: eq(id, $target)) @filter(type(Person)) "
                "source(func: uid(a)) { id } target(func: uid(b)) { id }",
                "source",
                "target",
            )
            # Without a condition, a person who is not found would be added as an empty node.
            both = "@if(eq(len(a), 1) AND eq(len(b), 1))"
            reply = self.change(f"uid(a) <{kind}> uid(b) .", find, variables, both)
            if id == "add_friend_only":
                return []
            found = json.loads(reply.json)
            return [[found["source"][0]["id"], kind, found["target"][0]["id"]]]
        if id in ("change", "change_any"):
            only = " @filter(type(Person))" if id == "change" else ""
            find = query(f"v as var(func: eq(id, $id)){only}")
            self.change('uid(v) <extra> "-1" .', find, variables, "@if(eq(len(v), 1))")
            return []
        return shaped(id, self.ask(POKEC[id], **given), given)

    def pokec_proof(self, id):
        if id in UNSUPPORTED:
            raise Unsupported(UNSUPPORTED[id])
        found = self.ask(PROOFS[id])
        rows = found.get("q", [])
        if id in ("add_big", "add_100_big"):
            [big] = found["big"]
            return [big["count"], found.get("p2", [{}])[0].get("sum(val(p))") or 0]
        if id == "add_pattern":
            return [rows[0].get("sum(val(c))") or 0 if rows else 0]
        if id in ("add_friend", "add_friend_only"):
            kind = "visits" if id == "add_friend" else "calls"
            pairs = [(row["id"], other["id"]) for row in rows for other in row[kind]]
            return [len(pairs), sum(a for a, _ in pairs), sum(b for _, b in pairs)]
        return [len(rows), sum(row["id"] for row in rows)]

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
        "The limit on how many relationships a query may read is raised. For the questions about "
        "Pokec, the client counts the groups for the number of different ages, drops the paths of "
        "two steps where there is a direct one, and takes the id of an added person from what it "
        "sent, as the reply names the new node by its uid."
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

    def prepare_writes(self):
        session = Session(self.address)
        # Each field of a type has to be on a line of its own.
        types = "".join(f"type L{n} {{\n  p{n}\n}}\n" for n in range(1, 8))
        schema = f"{MORE_SCHEMA}type Guest {{\n  id\n}}\n{types}"
        session.client.alter(pydgraph.Operation(schema=schema))
        session.close()

    def connect(self):
        return Session(self.address)

    def disk(self):
        return size_inside(self.box, "/dgraph")


SYSTEM = Dgraph
