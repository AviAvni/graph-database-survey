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
    Unsupported,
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


def either(*queries: dict) -> dict:
    return {"@type": "Or", "or": list(queries)}


def negated(query: dict) -> dict:
    return {"@type": "Not", "query": query}


def node(name: str, kind: str = "NodeValue") -> dict:
    """A variable, or the document with this address."""
    return {"@type": kind, "node" if ":" in name else "variable": name}


def triple(subject: str, predicate: str, value: str, add: bool = False) -> dict:
    return {
        "@type": "AddTriple" if add else "Triple",
        "subject": node(subject),
        "predicate": {"@type": "NodeValue", "node": predicate},
        "object": node(value, "Value"),
        **({"graph": "instance"} if add else {}),
    }


def same(left: dict, right: dict) -> dict:
    return {"@type": "Equals", "left": left, "right": right}


def select(names: list[str], *queries: dict) -> dict:
    return {"@type": "Select", "variables": names, "query": both(*queries)}


def distinct(names: list[str], *queries: dict) -> dict:
    return {"@type": "Distinct", "variables": names, "query": both(*queries)}


def first(count: int, *queries: dict) -> dict:
    return {"@type": "Limit", "limit": count, "query": both(*queries)}


def collect(name: str, into: str, *queries: dict) -> dict:
    """The list of all values that the queries find for this name."""
    return {
        "@type": "Collect", "template": [name], "into": variable(into), "query": both(*queries)
    }  # fmt: skip


def apply(operation: str, **names: str) -> dict:
    """An operation on lists. Every argument is a variable."""
    return {"@type": operation, **{name: variable(value) for name, value in names.items()}}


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


# The questions about Pokec.
ADULT = 18
DETAILS = ["id", "name", "age", "city"]
HOP = "knows>,friend>"
ALL_DETAILS = [triple("n", name, name) for name in DETAILS]
TYPE = "rdf:type"


def knows(source: str, link: str, friend: str) -> list[dict]:
    return [triple(source, "knows", link), triple(link, "friend", friend)]


def adult(name: str, age: str) -> list[dict]:
    older = {"@type": "Greater", "left": variable(age), "right": number(ADULT - 1)}
    return [triple(name, "age", age), older]


def counted(query: dict, into: str) -> dict:
    return {"@type": "Count", "query": query, "count": variable(into)}


def exactly(steps: int, adults: bool, id: int) -> dict:
    """Every path from this person, on which no relationship appears twice. Two neighbours on a
    path are the same only if somebody is their own friend, and nobody is."""
    names = [person(id), *(f"m{step}" for step in range(1, steps)), "n"]
    path = [part for i in range(steps) for part in knows(names[i], f"k{i}", names[i + 1])]
    apart = [different(f"k{i}", f"k{j}") for i in range(steps) for j in range(i + 2, steps)]
    only = adult("n", "age") if adults else []
    return select(["id"], distinct(["n"], *path, *apart), *only, triple("n", "id", "id"))


def different(one: str, other: str) -> dict:
    return negated(same(node(one), node(other)))


def pattern(id: int) -> dict:
    path = [*knows(person(id), "k0", "x"), *knows("x", "k1", "y"), *knows("y", "k2", "z")]
    last = [triple("k3", "friend", "z"), *(different("k3", f"k{i}") for i in range(3))]
    found = first(1, *path, different("k0", "k2"), *last, triple("n", "knows", "k3"))
    return select(DETAILS, found, *ALL_DETAILS)


def mutual(id: int) -> dict:
    there, back = knows(person(id), "k1", "m"), knows("m", "k2", person(id))
    years = triple("k1", "since", "out"), triple("k2", "since", "back")
    return select(["out", "id", "back"], *there, *back, *years, triple("m", "id", "id"))


def all_paths(source: int, target: int) -> dict:
    """The person in the middle, or the target itself if the two know each other."""
    start, end = person(source), person(target)
    direct = both(*knows(start, "k", end), same(node("m"), node(end)))
    middle = [negated(both(*knows(start, "k", end))), *knows(start, "k1", "m")]
    found = either(direct, both(*middle, *knows("m", "k2", end)))
    return select(["id"], found, triple("m", "id", "id"))


def by_age(*only: dict) -> dict:
    grouped = {
        "@type": "GroupBy",
        "group_by": ["age"],
        "template": ["p"],
        "grouped": variable("all"),
        "query": both(triple("p", "age", "age"), *only),
    }
    return select(["age", "count"], grouped, apply("Length", list="all", length="count"))


AGE_RANGE = select(
    ["low", "high", "sum", "count"],
    collect("age", "all", triple("p", "age", "age")),
    apply("RangeMin", list="all", result="low"),
    apply("RangeMax", list="all", result="high"),
    apply("Sum", list="all", result="sum"),
    apply("Length", list="all", length="count"),
)


def shortest(source: int, target: int, adults: bool, most: int = 15) -> dict:
    """One query that searches from both ends in turn, one step at a time. "from2" are the people
    who are two steps from the source and not closer, and "to2" those from whom it is two steps to
    the target. The first time that somebody is on both sides, a shortest path goes through them.
    A later step is only looked at if the earlier ones found nobody."""
    ends = {"from": person(source), "to": person(target)}

    def check(name: str) -> list[dict]:
        return adult(name, f"{name}_age") if adults else []

    def next_to(side: str, name: str, other: str) -> list[dict]:
        """The other person is one step further from this end."""
        link = f"{other}_link"
        return knows(name, link, other) if side == "from" else knows(other, link, name)[::-1]

    def way_back(side: str, steps: int) -> list[dict]:
        """From where the two sides met, each time to somebody who is one step closer."""
        found = []
        for i in range(steps, 0, -1):
            name, all_, here = f"{side}_way{i}", f"{side}_before{i}", f"{side}_on{i}"
            person_ = node("met") if i == steps else node(f"{side}_met{i}")
            found.append(triple(person_["variable"], "id", f"{side}_id{i}"))
            if i > 1:
                before = next_to("to" if side == "from" else "from", person_["variable"], name)
                near = f"{side}{i - 1}"
                found += [
                    collect(name, all_, *before),
                    apply("SetIntersection", list_a=all_, list_b=near, result=here),
                    apply("Member", member=f"{side}_met{i - 1}", list=here),
                ]
        return found

    def step(i: int) -> dict:
        """Of i steps, the first half is from the source."""
        done = {"from": (i + 1) // 2, "to": i // 2}
        side = "from" if i % 2 else "to"
        n = done[side]
        name, old, new = f"{side}_y{n}", f"{side}{n - 1}", f"{side}{n}"
        reach = (
            apply("Member", member=f"{side}_x{n}", list=old),
            *next_to(side, f"{side}_x{n}", name),
        )
        further = [
            collect(name, f"{side}_all{n}", *reach, *check(name)),
            apply(
                "SetDifference", list_a=f"{side}_all{n}", list_b=f"{side}_seen{n - 1}", result=new
            ),
            negated(same(variable(new), {"@type": "DataValue", "list": []})),
        ]
        both_sides = {"list_a": f"from{done['from']}", "list_b": f"to{done['to']}"}
        found = both(
            apply("SetIntersection", **both_sides, result=f"both{i}"),
            apply("Member", member="met", list=f"both{i}"),
            *way_back("from", done["from"]),
            *way_back("to", done["to"]),
            same(variable("steps"), number(i)),
        )
        if i == most:
            return both(*further, found)
        seen = f"{side}_seen{n}"
        remember = apply("SetUnion", list_a=f"{side}_seen{n - 1}", list_b=new, result=seen)
        return both(*further, either(found, both(remember, step(i + 1))))

    begin = []
    for side, end in ends.items():
        itself = triple(end, "id", f"{side}_id"), same(node(f"{side}_end"), node(end))
        begin += [
            collect(f"{side}_end", f"{side}0", *itself, *check(f"{side}_end")),
            same(variable(f"{side}_seen0"), variable(f"{side}0")),
        ]
    most_from, most_to = (most + 1) // 2, most // 2
    ids = [f"from_id{i}" for i in range(1, most_from + 1)]
    ids += [f"to_id{i}" for i in range(1, most_to + 1)]
    return select(["steps", *ids], first(1, *begin, step(1)))


def whole_path(steps: int, *ids) -> list[int]:
    """The people on the path between its ends, of whom the one in the middle is on both sides."""
    there, back = (steps + 1) // 2, steps // 2
    far = ids[8 : 8 + back]  # after the eight places for the first half
    return [*ids[:there], *far[-2::-1]] if back else []


def reached(adults: bool, names: list[str]) -> str:
    only = f', filter: {{age: {{ge: "{ADULT}"}}}}' if adults else ""
    return f"""query($id: ID!, $path: String!) {{
  Person(id: $id) {{ _path_to_Person(path: $path{only}) {{ {" ".join(names)} }} }}
}}"""


# Paths for GraphQL, where the second number of steps is not included. It visits everybody once, and
# also the person it starts from. So the repeated part starts one step later, because that person
# counts too if a path leads back.
PATHS = {
    "exact_2": f"{HOP},{HOP},({HOP}){{0,1}}",  # no step more, but everybody once
    "up_to_2": f"{HOP},({HOP}){{0,2}}",
    "up_to_2_adults": f"{HOP},({HOP}){{0,2}}",
    "up_to_2_details": f"{HOP},({HOP}){{0,2}}",
    "up_to_2_adults_details": f"{HOP},({HOP}){{0,2}}",
    "up_to_3_adults_details": f"{HOP},({HOP}){{0,3}}",
    "up_to_4_adults_details": f"{HOP},({HOP}){{0,4}}",
}
PERSON = triple("n", TYPE, "@schema:Person")
QUERIES = {
    "person_later": lambda id: select(
        DETAILS, PERSON, ALL_DETAILS[0], same(variable("id"), number(id)), *ALL_DETAILS[1:]
    ),
    "any_friend": lambda id: select(DETAILS, first(1, *knows(person(id), "k", "n")), *ALL_DETAILS),
    "ages": lambda: by_age(),
    "ages_adults": lambda: by_age(adult("p", "age")[1]),
    "ages_distinct": lambda: select(
        ["count"], counted(distinct(["age"], triple("p", "age", "age")), "count")
    ),
    # Whatever has an id, as the question names no label.
    "count": lambda: select(
        ["all", "ages"],
        counted(triple("n", "id", "id"), "all"),
        counted(triple("n", "age", "age"), "ages"),
    ),
    "age_range": lambda: AGE_RANGE,
    "exact_1": lambda id: exactly(1, False, id),
    "exact_3": lambda id: exactly(3, False, id),
    "exact_4": lambda id: exactly(4, False, id),
    "exact_1_adults": lambda id: exactly(1, True, id),
    "exact_2_adults": lambda id: exactly(2, True, id),
    "exact_3_adults": lambda id: exactly(3, True, id),
    "exact_4_adults": lambda id: exactly(4, True, id),
    "mutual": mutual,
    "pattern": pattern,
    "path": lambda source, target: shortest(source, target, adults=False),
    "path_adults": lambda source, target: shortest(source, target, adults=True),
    "all_paths": all_paths,
}


# A document has one class, which can have several others above it. A document of Big is also an L1
# to L7.
LABELS = [f"L{i}" for i in range(1, 8)]
BIG = {
    "@type": "Big",
    "p1": True,
    "p2": 42,
    "p3": "A text that is somewhat longer than the other one",
    "p4": "A short text",
    "p5": 234.434,
    "p6": 11.11,
    "p7": False,
}
TYPES = {bool: "xsd:boolean", int: "xsd:integer", str: "xsd:string", float: "xsd:double"}
SEVERAL_PEOPLE = {"@type": "Set", "@class": "Person"}
# What the writes need in the schema, besides what loading needs.
MORE_SCHEMA = [
    SCHEMA[0],
    SCHEMA[1]
    | {
        "extra": {"@type": "Optional", "@class": "xsd:integer"},
        "visits": SEVERAL_PEOPLE,
        "calls": SEVERAL_PEOPLE,
    },
    SCHEMA[2],
    {
        "@type": "Class",
        "@id": "Guest",
        "@key": {"@type": "Lexical", "@fields": ["id"]},
        "id": "xsd:integer",
    },
    *({"@type": "Class", "@id": label, "@abstract": []} for label in LABELS),
    {
        "@type": "Class",
        "@id": "Big",
        "@inherits": LABELS,
        "@key": {"@type": "Random"},
        **{name: TYPES[type(value)] for name, value in BIG.items() if name != "@type"},
    },
]
DOCUMENTS = {
    "add_person": lambda id: [{"@type": "Guest", "id": id}],
    "add_big": lambda: [BIG],
    "add_100_big": lambda: [BIG] * 100,
}


def connect(predicate: str, source: int, target: int) -> dict:
    ends = triple("a", "id", "from"), triple("b", "id", "to")
    given = same(node("a"), node(person(source))), same(node("b"), node(person(target)))
    return both(*given, *ends, triple("a", predicate, "b", add=True))


def extra(subject: str, add: bool) -> dict:
    value = {"@type": "Value", "data": {"@type": "xsd:integer", "@value": -1}}
    return triple(subject, "extra", "", add) | {"object": value}


def with_id(id: int) -> dict:
    return triple("n", "id", "") | {"object": {"@type": "Value", **one_number(id)}}


def one_number(value: int) -> dict:
    return {"data": {"@type": "xsd:integer", "@value": value}}


CHANGES = {
    "add_friend": lambda source, target: connect("visits", source, target),
    "add_friend_only": lambda source, target: connect("calls", source, target),
    "change": lambda id: both(triple(person(id), TYPE, "@schema:Person"), extra(person(id), True)),
    "change_any": lambda id: both(with_id(id), extra("n", True)),
}
NO_BARE_NODE = "Every document has a class and every other node is part of a triple, so there is "
NO_BARE_NODE += "no node without a label and a property."
UNSUPPORTED = {"add_empty": NO_BARE_NODE, "add_pattern": NO_BARE_NODE}


def connected(predicate: str) -> dict:
    ends = triple("a", "id", "x"), triple("b", "id", "y")
    return select(["count", "x_sum", "y_sum"],
        collect("x", "xs", triple("a", predicate, "b"), *ends),
        collect("y", "ys", triple("a", predicate, "b"), *ends),
        apply("Length", list="xs", length="count"),
        apply("Sum", list="xs", result="x_sum"),
        apply("Sum", list="ys", result="y_sum"),
    )  # fmt: skip


def is_a(name: str, label: str) -> dict:
    return {"@type": "IsA", "element": node(name), "type": {"@type": "NodeValue", "node": label}}


BIG_ONES = sums("p2", both(triple("n", "p2", "p2"), is_a("n", "L1"), is_a("n", "L7")))
CHANGED = sums("id", both(extra("n", False), triple("n", "id", "id")))
PROOFS = {
    "add_person": sums("id", both(triple("n", TYPE, "@schema:Guest"), triple("n", "id", "id"))),
    "add_big": BIG_ONES,
    "add_100_big": BIG_ONES,
    "add_friend": connected("visits"),
    "add_friend_only": connected("calls"),
    "change": CHANGED,
    "change_any": CHANGED,
}


ABOUT = {"author": "bench", "message": "People and whom they know"}


def plain(value):
    return value["@value"] if isinstance(value, dict) else value


def id_of(address: str) -> int:
    return int(address.rsplit("/", 1)[1])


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
        return [[plain(row[name]) for name in names] for row in reply["bindings"]]

    def change(self, query: dict) -> list[list]:
        """Gives the ids of the two people if it connects them."""
        body = {"query": query, "commit_info": ABOUT}
        [row] = self.send("POST", "woql/admin/people", json=body)["bindings"]
        return [[plain(row["from"]), plain(row["to"])]] if "from" in row else []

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

    def add(self, documents) -> list[str]:
        return self.send("POST", "document/admin/people", params=ABOUT, json=documents)

    def write_one(self, row):
        self.add(document(row))

    def write_many(self, rows):
        self.add([document(row) for row in rows])

    def pokec(self, id, given):
        if id in UNSUPPORTED:
            raise Unsupported(UNSUPPORTED[id])
        if id == "person":
            return [[given["id"], *self.lookup(given["id"])]]
        if id in PATHS:
            return self.reached(PATHS[id], given["id"], "adults" in id, "details" in id)
        if id in DOCUMENTS:
            made = self.add(DOCUMENTS[id](**given))
            return [[id_of(made[0])]] if id == "add_person" else []
        if id in CHANGES:
            return self.change(CHANGES[id](**given))
        rows = self.woql(QUERIES[id](**given))
        if id == "age_range":
            [[low, high, total, count]] = rows
            return [[low, high, total / count]]
        if id in ("path", "path_adults"):
            return [[[given["source"], *whole_path(*row), given["target"]]] for row in rows]
        if id == "all_paths":
            source, target = given["source"], given["target"]
            return [[[source, target] if m == target else [source, m, target]] for [m] in rows]
        return rows

    def pokec_proof(self, id):
        if id in UNSUPPORTED:
            raise Unsupported(UNSUPPORTED[id])
        found = self.woql(PROOFS[id])
        return found[0] if found else [0, 0]

    def reached(self, path: str, id: int, adults: bool, details: bool) -> list[list]:
        names = DETAILS if details else ["id"]
        found = self.graphql(reached(adults, names), id=person(id), path=path)["_path_to_Person"]
        return [[row[name] for name in names] for row in found]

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
        "author and a message, and all versions of the graph are kept. For the questions about "
        "Pokec, exactly this many steps use WOQL, which follows every path, and a shortest path is "
        "a search from both ends, written in WOQL."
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

    def prepare_writes(self):
        client = self.connect()
        about = ABOUT | {"graph_type": "schema", "full_replace": "true"}
        client.send("POST", "document/admin/people", params=about, json=MORE_SCHEMA)
        client.close()

    def disk(self):
        return size_inside(self.box, "/app/terminusdb/storage")


SYSTEM = TerminusDB
