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
from gremlin_python.process.traversal import Column, P, Scope

from bench.system import Client, System, container, docker, port_of, size_inside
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
        "because the built-in step needs a separate analytics engine."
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

    def connect(self):
        return Graph(self.address)

    def disk(self):
        docker("exec", self.box, "sync")
        return size_inside(self.box, "/var/lib/janusgraph")


SYSTEM = JanusGraph
