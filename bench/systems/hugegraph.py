# /// script
# requires-python = ">=3.12"
# dependencies = ["requests==2.32.5"]
# ///
"""Apache HugeGraph, with RocksDB, the storage of its container image."""

import json
import time
from contextlib import contextmanager

import requests

from bench.system import (
    LABEL,
    WHOLE,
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

IMAGE = (
    "hugegraph/hugegraph:1.7.0"
    "@sha256:077b89e1f2d5e228d99598bdb537161fb2e8a7b5abedf4724d97cf4de11529ba"
)
LOADER = (
    "hugegraph/loader:1.7.0@sha256:c38b37562ac71d3b9a8237b0d293c81c2de36942a0256443de93134d662a773f"
)
GRAPH = "/graphspaces/DEFAULT/graphs/hugegraph"
# The server gives up on a request after 30 seconds by default. Only our limit should count.
START = """
sed -i 's/^evaluationTimeout:.*/evaluationTimeout: 1200000/' conf/gremlin-server.yaml
echo >> conf/rest-server.properties
echo restserver.request_timeout=1200 >> conf/rest-server.properties
echo gremlinserver.timeout=1200 >> conf/rest-server.properties
exec ./docker-entrypoint.sh
"""
# The start script gives Java half of the free memory of the whole machine, which can be more than
# the container may use, and then the server is killed. The image asks for half of the container's
# memory, so it gets that. The rest is what the image sets.
JAVA = (
    "-XX:+UnlockExperimentalVMOptions -XX:+UseContainerSupport -XX:MaxRAMPercentage=50 "
    "-XshowSettings:vm --add-exports=java.base/jdk.internal.reflect=ALL-UNNAMED -Xmx2g"
)
# The person's id is the vertex id, which every lookup by id can use.
SCHEMA = """
schema.propertyKey("name").asText().ifNotExist().create();
schema.propertyKey("age").asInt().ifNotExist().create();
schema.propertyKey("city").asText().ifNotExist().create();
schema.propertyKey("since").asInt().ifNotExist().create();
schema.vertexLabel("Person").useCustomizeNumberId().properties("name", "age", "city")
    .ifNotExist().create();
schema.edgeLabel("KNOWS").sourceLabel("Person").targetLabel("Person").properties("since")
    .ifNotExist().create();
"""
SUMS = "fold().project('count', 'sum').by(count(local)).by(coalesce(unfold().sum(), constant(0)))"
ADD = (
    "g.V(friend).as('friend').addV('Person').property(T.id, pid).property('name', name)"
    ".property('age', age).property('city', city)"
    ".addE('KNOWS').to('friend').property('since', since).iterate()"
)
# Rows are lists, not maps, because the server refuses a request larger than 64 KB.
ADD_MANY = """
rows.each { pid, name, age, city, friend, since ->
  g.V(friend).as('friend').addV('Person').property(T.id, pid).property('name', name)
   .property('age', age).property('city', city)
   .addE('KNOWS').to('friend').property('since', since).iterate()
}
1
"""
# The traverser asks for a limit on the number of steps. The longest shortest path of the small
# graph has 6. With a limit of 100 it ran out of memory on people who have no path.
MAX_DEPTH = 15


class Graph(Client):
    def __init__(self, url: str):
        self.url = url
        self.http = requests.Session()

    def send(self, method: str, path: str, **options) -> dict:
        reply = self.http.request(method, self.url + path, timeout=1200, **options)
        if reply.status_code == 503:  # too many requests at once: "try again later"
            raise Retry(reply.text)
        if "Interrupted, maybe it is timed out or uses too much memory" in reply.text:
            # Its time limit is higher than ours, so this was its memory monitor.
            raise RuntimeError("It stopped the query because its Java memory was almost full.")
        if not reply.ok:
            raise RuntimeError(f"{reply.status_code} {reply.text[:600]}")
        return reply.json()

    def patiently(self, ask, *arguments, **options):
        """A read that the server is too busy for is sent again. A write raises Retry instead."""
        for attempt in range(1000):
            try:
                return ask(*arguments, **options)
            except Retry:
                time.sleep(min(0.001 * 2**attempt, 0.05))
        raise RuntimeError("a read was refused 1,000 times because the server was busy")

    def gremlin(self, script: str, **bindings) -> list:
        body = {
            "gremlin": script,
            "bindings": bindings,
            "language": "gremlin-groovy",
            "aliases": {"graph": "DEFAULT-hugegraph", "g": "__g_DEFAULT-hugegraph"},
        }
        return self.send("POST", "/gremlin", json=body)["result"]["data"]

    def totals(self) -> list[int]:
        try:
            people = self.sums("g.V().hasLabel('Person').values('age')")
        except RuntimeError as error:  # a query may read 800,000 records
            if "Too many records" not in str(error):
                raise
            some = "g.V((low..<high).collect()).values('age')"
            most = 1_200_000  # the large graph and everybody whom a run adds
            people = in_parts(most, lambda low, high: self.sums(some, low=low, high=high))
        if people[0] < WHOLE:
            knows = self.sums("g.E().hasLabel('KNOWS').values('since')")
        else:
            some = "g.V((low..<high).collect()).outE('KNOWS').values('since')"
            knows = in_parts(people[0], lambda low, high: self.sums(some, low=low, high=high))
        return [*people, *knows]

    def sums(self, which: str, **ids) -> list[int]:
        """How many numbers there are, and their sum."""
        [found] = self.patiently(self.gremlin, f"{which}.{SUMS}", **ids)
        return [found["count"], found["sum"]]

    def lookup(self, id: int) -> list:
        query = "g.V(pid).project('name', 'age', 'city').by('name').by('age').by('city')"
        [row] = self.patiently(self.gremlin, query, pid=id)
        return [row["name"], row["age"], row["city"]]

    def within(self, id: int, steps: int) -> list[int]:
        query = (
            "g.V(pid).repeat(out('KNOWS').dedup()).times(steps.intValue()).emit().dedup()"
            f".hasId(neq(pid)).id().{SUMS}"
        )
        [row] = self.patiently(self.gremlin, query, pid=id, steps=steps)
        return [row["count"], row["sum"]]

    def by_city(self, low: int, high: int) -> list[list]:
        # has('age', ...) is refused without an index on the age, so the filter is a where().
        query = (
            "g.V().hasLabel('Person').where(values('age').is(between(low, high)))"
            ".group().by('city').by(values('age').fold().project('count', 'sum')"
            ".by(count(local)).by(sum(local))).unfold().order().by(keys)"
        )
        rows = self.patiently(self.gremlin, query, low=low, high=high)
        return [[city, one["count"], one["sum"]] for row in rows for city, one in row.items()]

    def distance(self, source: int, target: int) -> int | None:
        """The server's own shortest path API."""
        query = {"source": source, "target": target, "direction": "OUT", "label": "KNOWS"}
        query["max_depth"] = MAX_DEPTH
        url = f"{GRAPH}/traversers/shortestpath"
        path = self.patiently(self.send, "GET", url, params=query)["path"]
        return len(path) - 1 if path else None

    def write_one(self, row: dict) -> None:
        values = {key: value for key, value in row.items() if key != "id"}
        self.gremlin(ADD, pid=row["id"], **values)

    def write_many(self, rows: list[dict]) -> None:
        keys = ("id", "name", "age", "city", "friend", "since")
        self.gremlin(ADD_MANY, rows=[[row[key] for key in keys] for row in rows])

    def close(self) -> None:
        self.http.close()


class HugeGraph(System):
    name = "HugeGraph"
    version = "1.7.0"
    kind = "server"
    client = "REST API with Gremlin, requests 2.32.5"
    loader = "HugeGraph-Loader 1.7.0, with the person's id as the vertex id"
    defaults = "A commit is written but not synced to disk, so a power loss can undo it."
    sync = "none"
    synced = "There is no documented setting that makes a commit wait for the disk."
    note = (
        "Shortest paths use its REST traverser, which wants a limit on the steps. The limit is 15, "
        "because it ran out of memory with 100. A read that the server is too busy for is sent "
        "again. Its start script sizes the Java heap by the whole machine and not by the memory "
        "limit, so the heap is set to 2 GB. Its limit of 30 seconds for a request is raised."
    )

    def convert(self, people, knows, folder):
        folder.chmod(0o755)
        self.files = folder
        for source in (people, knows):
            (folder / source.name).write_bytes(source.read_bytes())
            (folder / source.name).chmod(0o644)
        (folder / "job").mkdir()
        (folder / "job" / "schema.groovy").write_text(SCHEMA)

        def read(name: str) -> dict:
            return {"type": "FILE", "path": f"/files/{name}", "format": "CSV"}

        vertices = {"label": "Person", "id": "id"}
        edges = {"label": "KNOWS", "source": ["source"], "target": ["target"]}
        structs = [
            {"id": "1", "input": read(people.name), "vertices": [vertices], "edges": []},
            {"id": "2", "input": read(knows.name), "vertices": [], "edges": [edges]},
        ]
        job = {"version": "2.0", "structs": structs}
        (folder / "job" / "struct.json").write_text(json.dumps(job))
        return folder / people.name, folder / knows.name

    @contextmanager
    def running(self, folder, synced):
        java = ("-e", f"JAVA_OPTS={JAVA}")
        with container(IMAGE, *java, ports=(8080,), command=("bash", "-c", START)) as self.box:
            self.url = f"http://127.0.0.1:{port_of(self.box, 8080)}"
            client = Graph(self.url)
            wait_until(lambda: client.send("GET", "/graphs")["graphs"] == ["hugegraph"], 300)
            yield

    def load(self, people, knows):
        docker(
            "run", "--rm", "--label", LABEL, "--network", f"container:{self.box}",
            "-v", f"{self.files}:/files:ro", "--entrypoint", "bash", LOADER,
            "bin/hugegraph-loader.sh", "-g", "hugegraph", "-f", "/files/job/struct.json",
            "-s", "/files/job/schema.groovy", "-h", "127.0.0.1", "-p", "8080",
        )  # fmt: skip

    def connect(self):
        return Graph(self.url)

    def disk(self):
        docker("exec", self.box, "sync")
        return size_inside(self.box, "/hugegraph-server/rocksdb-data")


SYSTEM = HugeGraph
