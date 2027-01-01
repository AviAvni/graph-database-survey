# /// script
# requires-python = ">=3.12"
# dependencies = ["gremlinpython==3.8.2"]
# ///
"""JanusGraph, with BerkeleyDB JE, the storage of its container image."""

import csv
import uuid
from contextlib import contextmanager
from xml.sax.saxutils import escape

from gremlin_python.driver.client import Client as ScriptClient
from gremlin_python.driver.driver_remote_connection import DriverRemoteConnection
from gremlin_python.process.anonymous_traversal import traversal
from gremlin_python.process.graph_traversal import __
from gremlin_python.process.traversal import Column, P, Scope, T

from bench.system import (
    Client,
    System,
    Unsupported,
    container,
    docker,
    port_of,
    size_inside,
)
from probes.common import wait_until

IMAGE = (
    "janusgraph/janusgraph:1.2.0"
    "@sha256:de20eecf766f639ed31c5c3d6c18e0f82669b83d9ec91f477935643eb7ea2b65"
)
# The image asks for a 4 GB Java heap, all of it touched at the start, which does not fit in the
# container's 4 GB.
HEAP = "-Xms2g -Xmx2g"
SCHEMA = """
m = graph.openManagement()
pid = m.makePropertyKey('id').dataType(Long.class).make()
m.makePropertyKey('name').dataType(String.class).make()
m.makePropertyKey('age').dataType(Integer.class).make()
m.makePropertyKey('city').dataType(String.class).make()
m.makePropertyKey('since').dataType(Integer.class).make()
person = m.makeVertexLabel('Person').make()
m.makeEdgeLabel('KNOWS').make()
m.buildIndex('personById', Vertex.class).addKey(pid).indexOnly(person).buildCompositeIndex()
m.commit()
"""
ADD = """
rows.each { row ->
  g.V().has('Person', 'id', row.friend).as('friend')
   .addV('Person').property('id', row.id).property('name', row.name)
   .property('age', row.age).property('city', row.city)
   .addE('KNOWS').to('friend').property('since', row.since).iterate()
}
1
"""
# The server takes requests of at most 64 KB, so a large transaction is sent in parts.
PART = 250


def sums(found):
    """How many values, and their sum."""
    return found.fold().project("count", "sum").by(__.count(Scope.local)).by(__.sum_(Scope.local))


# The questions of bench/pokec.py, as Gremlin traversals. Their results are maps with the keys in
# the order of the columns, or lists, or single values.
def person(g, id: int):
    return g.V().has("Person", "id", id)


def details(found):
    return found.project("id", "name", "age", "city").by("id").by("name").by("age").by("city")


def adults(found):
    return found.has("age", P.gte(18))


def ages(found):
    counted = found.group_count().by("age").unfold()
    return counted.project("age", "people").by(Column.keys).by(Column.values)


def step(found, number: int):
    """One hop that keeps its edge, to compare it with others."""
    return found.out_e("KNOWS").as_(f"e{number}").in_v()


def exact(id: int, g, steps: int, only_adults: bool):
    """A path may not use an edge twice. For three steps and four, hops that could be the same
    edge are compared."""
    found = person(g, id)
    for number in range(1, steps + 1):
        if steps < 3:
            found = found.out("KNOWS")
        elif number < 3:
            found = step(found, number)
        else:
            found = found.out_e("KNOWS")
            for earlier in range(1, number - 1):
                found = found.where(P.neq(f"e{earlier}"))
            found = found.as_(f"e{number}").in_v()
    if only_adults:
        found = adults(found)
    return (found.dedup() if steps > 1 else found).values("id")


def up_to(id: int, g, steps: int, only_adults: bool, with_details: bool):
    found = person(g, id).repeat(__.out("KNOWS").dedup()).times(steps).emit().dedup()
    if only_adults:
        found = adults(found)
    return details(found) if with_details else found.values("id")


def pattern(g, id: int):
    found = step(step(person(g, id), 1), 2)
    found = found.out_e("KNOWS").where(P.neq("e1")).as_("e3").in_v().in_e("KNOWS")
    for number in (1, 2, 3):
        found = found.where(P.neq(f"e{number}"))
    return details(found.out_v().limit(1))


def path(g, source: int, target: int, only_adults: bool = False):
    """A breadth first search, like distance(). It gives the ids on the way, or nothing."""
    start, hop = person(g, source), __.out("KNOWS")
    if only_adults:
        start, hop = adults(start), adults(hop)
    found = start.repeat(hop.dedup()).until(__.has("id", target)).limit(1).path().by("id")
    return found.where(__.count(Scope.local).is_(P.lte(16)))


def all_paths(g, source: int, target: int):
    """All shortest paths of at most two steps: those of two only if there is none of one.
    choose(), unlike coalesce(), keeps the whole path of the branch that it takes."""
    one = __.out("KNOWS").has("id", target)
    two = __.out("KNOWS").out("KNOWS").has("id", target)
    return person(g, source).choose(one, one, two).path().by("id")


def befriend(g, source: int, target: int, label: str):
    return person(g, source).as_("a").V().has("Person", "id", target).add_e(label).from_("a")


def add_friend(g, source: int, target: int):
    found = befriend(g, source, target, "VISITS").project("source", "type", "target")
    return found.by(__.out_v().values("id")).by(T.label).by(__.in_v().values("id"))


BIG_LABELS = Unsupported("A node has exactly one label here, and this needs seven.")
POKEC = {
    "person": lambda g, id: details(person(g, id)),
    "person_later": lambda g, id: details(g.V().has_label("Person").where(__.has("id", id))),
    "any_friend": lambda g, id: details(person(g, id).out("KNOWS").limit(1)),
    "ages": lambda g: ages(g.V().has_label("Person")),
    "ages_adults": lambda g: ages(adults(g.V().has_label("Person"))),
    "ages_distinct": lambda g: g.V().has_label("Person").values("age").dedup().count(),
    "count": lambda g: (
        g.V()
        .fold()
        .project("people", "aged")
        .by(__.count(Scope.local))
        .by(__.unfold().values("age").count())
    ),
    "age_range": lambda g: (
        g.V()
        .has_label("Person")
        .values("age")
        .fold()
        .project("low", "high", "mean")
        .by(__.unfold().min_())
        .by(__.unfold().max_())
        .by(__.unfold().mean())
    ),
    "mutual": lambda g, id: (
        person(g, id)
        .as_("n")
        .out_e("KNOWS")
        .as_("one")
        .in_v()
        .as_("m")
        .out_e("KNOWS")
        .as_("two")
        .in_v()
        .where(P.eq("n"))
        .select("one", "m", "two")
        .by("since")
        .by("id")
        .by("since")
    ),
    "pattern": pattern,
    "path": path,
    "path_adults": lambda g, source, target: path(g, source, target, only_adults=True),
    "all_paths": all_paths,
    "add_person": lambda g, id: g.add_v("Guest").property("id", id).values("id"),
    "add_empty": lambda g: g.add_v(),
    "add_big": BIG_LABELS,
    "add_100_big": BIG_LABELS,
    "add_friend": add_friend,
    "add_friend_only": lambda g, source, target: befriend(g, source, target, "CALLS"),
    "add_pattern": lambda g: g.add_v().as_("a").add_v().add_e("MEETS").from_("a"),
    "change": lambda g, id: person(g, id).property("extra", -1),
    # The index on the id belongs to the label, so this looks at every vertex.
    "change_any": lambda g, id: g.V().has("id", id).property("extra", -1),
}
for steps in (1, 2, 3, 4):
    for only in (False, True):
        name = f"exact_{steps}{'_adults' if only else ''}"
        POKEC[name] = lambda g, id, steps=steps, only=only: exact(id, g, steps, only)
for steps, only, all_of in (
    *((2, only, all_of) for all_of in (False, True) for only in (False, True)),
    (3, True, True),
    (4, True, True),
):
    name = f"up_to_{steps}{'_adults' if only else ''}{'_details' if all_of else ''}"
    POKEC[name] = lambda g, id, steps=steps, only=only, all_of=all_of: up_to(
        id, g, steps, only, all_of
    )


def between(g, label: str):
    found = g.E().has_label(label).fold().project("count", "source", "target")
    found = found.by(__.count(Scope.local))
    for end in (__.unfold().out_v(), __.unfold().in_v()):
        found = found.by(__.coalesce(end.values("id").sum_(), __.constant(0)))
    return found


def numbers(found):
    """How many ids there are, and their sum."""
    found = found.values("id").fold().project("count", "sum").by(__.count(Scope.local))
    return found.by(__.coalesce(__.unfold().sum_(), __.constant(0)))


POKEC_PROOFS = {
    "add_person": lambda g: numbers(g.V().has_label("Guest")),
    "add_empty": lambda g: g.V().count(),
    "add_friend": lambda g: between(g, "VISITS"),
    "add_friend_only": lambda g: between(g, "CALLS"),
    "add_pattern": lambda g: g.E().has_label("MEETS").count(),
    "change": lambda g: numbers(g.V().has_label("Person").has("extra", -1)),
}
POKEC_PROOFS["change_any"] = POKEC_PROOFS["change"]
WRITES_SCHEMA = """
m = graph.openManagement()
m.makePropertyKey('extra').dataType(Integer.class).make()
m.makeVertexLabel('Guest').make()
['VISITS', 'CALLS', 'MEETS'].each { m.makeEdgeLabel(it).make() }
m.commit()
1
"""


class Graph(Client):
    def __init__(self, address: str):
        self.address = address
        self.connection = DriverRemoteConnection(address, "g", pool_size=1)
        self.g = traversal().with_remote(self.connection)
        self.session = None

    def person(self, id: int, start=None):
        return (start or self.g).V().has("Person", "id", id)

    def totals(self) -> list[int]:
        people = sums(self.g.V().has_label("Person").values("age")).next()
        knows = sums(self.g.E().has_label("KNOWS").values("since")).next()
        return [people["count"], people.get("sum", 0), knows["count"], knows.get("sum", 0)]

    def lookup(self, id: int) -> list:
        found = self.person(id).project("name", "age", "city").by("name").by("age").by("city")
        row = found.next()
        return [row["name"], row["age"], row["city"]]

    def within(self, id: int, steps: int) -> list[int]:
        found = self.person(id).repeat(__.out("KNOWS")).times(steps).emit().dedup()
        found = found.has("id", P.neq(id)).values("id").fold()
        row = (
            found.project("count", "sum")
            .by(__.count(Scope.local))
            .by(__.coalesce(__.unfold().sum_(), __.constant(0)))
            .next()
        )
        return [row["count"], row["sum"]]

    def by_city(self, low: int, high: int) -> list[list]:
        found = self.g.V().has_label("Person").has("age", P.between(low, high))
        of_city = sums(__.values("age"))
        rows = found.group().by("city").by(of_city).unfold().order().by(Column.keys).to_list()
        return [[city, one["count"], one["sum"]] for row in rows for city, one in row.items()]

    def distance(self, source: int, target: int) -> int | None:
        """A breadth first search, which TinkerPop has no other way to write for one machine."""
        found = (
            self.person(target)
            .aggregate("target")
            .V()
            .has("Person", "id", source)
            .as_("source")
            .repeat(__.out("KNOWS").dedup())
            .until(__.where(P.within(["target"])))
            .limit(1)
            .path()
            .from_("source")
            .count(Scope.local)
            .to_list()
        )
        return found[0] - 1 if found else None

    def write_one(self, row: dict) -> None:
        (
            self.person(row["friend"])
            .as_("friend")
            .add_v("Person")
            .property("id", row["id"])
            .property("name", row["name"])
            .property("age", row["age"])
            .property("city", row["city"])
            .add_e("KNOWS")
            .to("friend")
            .property("since", row["since"])
            .iterate()
        )

    def write_many(self, rows: list[dict]) -> None:
        """Scripts in a session, which keeps one transaction over several requests."""
        if not self.session:
            self.session = ScriptClient(self.address, "g", pool_size=1, session=str(uuid.uuid4()))
        for start in range(0, len(rows), PART):
            self.session.submit(ADD, {"rows": rows[start : start + PART]}).all().result()
        self.session.submit("graph.tx().commit()").all().result()

    def pokec(self, id, given):
        question = POKEC[id]
        if isinstance(question, Unsupported):
            raise question
        found = question(self.g, **given)
        if id in ("add_empty", "add_friend_only", "add_pattern", "change", "change_any"):
            found.iterate()
            return []
        rows = found.to_list()
        if id in ("path", "path_adults", "all_paths"):
            return [[list(one.objects)] for one in rows]
        return [list(row.values()) if isinstance(row, dict) else [row] for row in rows]

    def pokec_proof(self, id):
        if isinstance(POKEC[id], Unsupported):
            raise POKEC[id]
        row = POKEC_PROOFS[id](self.g).next()
        return list(row.values()) if isinstance(row, dict) else [row]

    def close(self) -> None:
        if self.session:
            self.session.close()
        self.connection.close()


class JanusGraph(System):
    name = "JanusGraph"
    version = "1.2.0"
    kind = "server"
    client = "Gremlin over WebSocket, gremlinpython 3.8.2"
    loader = "Gremlin io() step, reading the data as GraphML, with a composite index on the id"
    defaults = "Every commit reaches the disk before it is confirmed (BerkeleyDB JE storage)."
    sync = "default"
    synced = "This is the default."
    note = (
        "It has no CSV loader. The image's Java heap of 4 GB does not fit in the memory limit, so "
        "the heap is set to 2 GB. A shortest path is a breadth-first search written in Gremlin, "
        "because the built-in step needs a separate analytics engine. Its limit of 30 seconds for "
        "a traversal is raised."
    )

    def convert(self, people, knows, folder):
        """GraphML, one of the formats that the io() step reads."""
        folder.chmod(0o755)
        self.files = folder
        keys = [("labelV", "node", "string"), ("id", "node", "long"), ("name", "node", "string")]
        keys += [("age", "node", "int"), ("city", "node", "string")]
        keys += [("labelE", "edge", "string"), ("since", "edge", "int")]
        graph = folder / "graph.graphml"
        with graph.open("w", encoding="utf-8") as out:
            out.write('<?xml version="1.0" encoding="UTF-8"?>\n')
            out.write('<graphml xmlns="http://graphml.graphdrawing.org/xmlns">\n')
            for name, of, kind in keys:
                out.write(f'<key id="{name}" for="{of}" attr.name="{name}" attr.type="{kind}"/>\n')
            out.write('<graph id="G" edgedefault="directed">\n')
            with people.open(encoding="utf-8", newline="") as rows:
                for row in csv.DictReader(rows):
                    data = "".join(f'<data key="{k}">{escape(v)}</data>' for k, v in row.items())
                    out.write(f'<node id="{row["id"]}"><data key="labelV">Person</data>{data}')
                    out.write("</node>\n")
            with knows.open(encoding="utf-8", newline="") as rows:
                for row in csv.DictReader(rows):
                    out.write(f'<edge source="{row["source"]}" target="{row["target"]}">')
                    out.write('<data key="labelE">KNOWS</data>')
                    out.write(f'<data key="since">{row["since"]}</data></edge>\n')
            out.write("</graph>\n</graphml>\n")
        graph.chmod(0o644)
        return graph, graph

    @contextmanager
    def running(self, folder, synced):
        options = ["-v", f"{self.files}:/files:ro", "-e", f"JAVA_OPTIONS={HEAP}"]
        # It stops a traversal after 30 seconds by default. Only our limit should count.
        options += ["-e", "gremlinserver.evaluationTimeout=1200000"]
        with container(IMAGE, *options, ports=(8182,)) as self.box:
            self.address = f"ws://127.0.0.1:{port_of(self.box, 8182)}/gremlin"
            wait_until(lambda: self.script("1") == [1], 300)
            yield

    def script(self, text: str, timeout: int = 30) -> list:
        client = ScriptClient(self.address, "g", pool_size=1)
        try:
            options = {"evaluationTimeout": timeout * 1000}
            return client.submit(text, request_options=options).all().result()
        finally:
            client.close()

    def load(self, people, knows):
        self.script(SCHEMA + "1")
        # The server stops a script after 30 seconds unless the request asks for longer.
        self.script(f"g.io('/files/{people.name}').read().iterate()", timeout=1200)

    def prepare_writes(self):
        self.script(WRITES_SCHEMA)

    def connect(self):
        return Graph(self.address)

    def disk(self):
        docker("exec", self.box, "sync")
        return size_inside(self.box, "/var/lib/janusgraph")


SYSTEM = JanusGraph
