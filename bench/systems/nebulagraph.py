# /// script
# requires-python = ">=3.12"
# dependencies = ["nebula3-python==3.8.3"]
# ///
"""NebulaGraph. Its three services run on a network of their own, which is removed afterwards."""

import urllib.request
from contextlib import contextmanager

from nebula3.Config import Config
from nebula3.gclient.net import ConnectionPool

from bench.system import (
    LABEL,
    WHOLE,
    Client,
    System,
    Unsupported,
    container,
    docker,
    in_parts,
    port_of,
)
from probes.common import wait_until

VERSION = "3.8.0"
DIGESTS = {
    "metad": "ab687bd32d3e441d436842b41427ba0961a5e169c46997ef03fa4dcfd5388b35",
    "storaged": "7142642ee69001a5b5c50520196538d58bb2ec3930707c067cb4c4e2be3890f9",
    "graphd": "1040573cc684ea6cc5e673b667422e9abab607c9d553c2c17c7bac6ad8a74e05",
}
# The services together get the memory and the processors that any other system gets.
MEMORY = {"metad": "512m", "storaged": "2g", "graphd": "1536m"}
PROCESSORS = ("--cpuset-cpus", "0,1")
IMPORTER = (
    "vesoft/nebula-importer:v4.1.0"
    "@sha256:088e152808e4c8982c03e08f5c46c468a4aab8e080542da3a62ac1f8493d81a6"
)
PARTITIONS = 100  # the default of CREATE SPACE
SCHEMA = [
    "USE people",
    "CREATE TAG Person(name string, age int, city string)",
    "CREATE EDGE KNOWS(since int)",
    "CREATE TAG INDEX person ON Person()",  # for the queries that start from all people
]
IMPORT = """\
client:
  version: v3
  address: graphd0:9669
  user: root
  password: nebula
manager:
  spaceName: people
sources:
  - path: ./people.csv
    csv: {delimiter: ",", withHeader: true}
    tags:
      - name: Person
        id: {type: INT, index: 0}
        props:
          - {name: name, type: STRING, index: 1}
          - {name: age, type: INT, index: 2}
          - {name: city, type: STRING, index: 3}
  - path: ./knows.csv
    csv: {delimiter: ",", withHeader: true}
    edges:
      - name: KNOWS
        src: {id: {type: INT, index: 0}}
        dst: {id: {type: INT, index: 1}}
        props:
          - {name: since, type: INT, index: 2}
"""
# GO, FETCH and FIND PATH take no parameter where an id goes, but they take ids from a pipe.
WITHIN = (
    "YIELD $id AS id | GO 1 TO {steps} STEPS FROM $-.id OVER KNOWS WHERE id($$) != $id "
    "YIELD DISTINCT id($$) AS other | YIELD count(*), sum($-.other)"
)


class Graph(Client):
    def __init__(self, port: int):
        self.pool = ConnectionPool()
        assert self.pool.init([("127.0.0.1", port)], Config())
        self.session = self.pool.get_session("root", "nebula")

    def use(self) -> "Graph":
        self.rows("USE people")
        return self

    def rows(self, statement: str, **parameters) -> list[list]:
        result = self.session.execute_py(statement, parameters or None)
        if not result.is_succeeded():
            raise RuntimeError(result.error_msg())
        return [[v.cast() for v in result.row_values(i)] for i in range(result.row_size())]

    def totals(self) -> list[int]:
        people = self.rows("MATCH (p:Person) RETURN count(p), sum(p.Person.age)")
        if people[0][0] < WHOLE:
            [knows] = self.rows(
                "MATCH (:Person)-[k:KNOWS]->(:Person) RETURN count(k), sum(k.since)"
            )
        else:  # on the large graph this needs more memory than the storage service may use
            knows = in_parts(people[0][0], self.knows_of)
        return [*people[0], *knows]

    def knows_of(self, low: int, high: int) -> list[int]:
        ids = ", ".join(map(str, range(low, high)))
        found = self.rows(
            f"GO FROM {ids} OVER KNOWS YIELD properties(edge).since AS since "
            "| YIELD count(*), sum($-.since)"
        )
        return found[0] if found else [0, 0]

    def lookup(self, id: int) -> list:
        [row] = self.rows(
            "YIELD $id AS id | FETCH PROP ON Person $-.id YIELD properties(vertex).name, "
            "properties(vertex).age, properties(vertex).city",
            id=id,
        )
        return row

    def within(self, id: int, steps: int) -> list[int]:
        found = self.rows(WITHIN.format(steps=steps), id=id)
        return found[0] if found else [0, 0]  # no row if there is nobody to count

    def by_city(self, low: int, high: int) -> list[list]:
        return self.rows(
            "MATCH (p:Person) WHERE p.Person.age >= $low AND p.Person.age < $high "
            "RETURN p.Person.city AS city, count(p), sum(p.Person.age) ORDER BY city",
            low=low,
            high=high,
        )

    def distance(self, source: int, target: int) -> int | None:
        # UPTO is 5 steps if not given. All shortest paths come back, and one is enough.
        found = self.rows(
            "YIELD $source AS source, $target AS target | "
            "FIND SHORTEST PATH FROM $-.source TO $-.target OVER KNOWS UPTO 30 STEPS "
            "YIELD path AS p | YIELD length($-.p) | LIMIT 1",
            source=source,
            target=target,
        )
        return found[0][0] if found else None

    def write_one(self, row: dict) -> None:
        raise Unsupported(
            "NebulaGraph has no transactions. Adding a person and their relationship takes two "
            "statements, and one can succeed without the other."
        )

    def write_many(self, rows: list[dict]) -> None:
        raise Unsupported(
            "NebulaGraph has no transactions, so 1,000 people cannot be added in one."
        )

    def close(self) -> None:
        self.session.release()
        self.pool.close()


class NebulaGraph(System):
    name = "NebulaGraph"
    version = "3.8.0"
    kind = "server"
    client = "NebulaGraph's protocol, nebula3-python 3.8.3"
    loader = "nebula-importer 4.1.0, with the person's id as the vertex id"
    defaults = "A commit is written but not synced to disk, so a power loss can undo it."
    sync = "option"
    synced = "--rocksdb_wal_sync=true on the storage service"
    note = (
        "Its services learn of a new schema at their next heartbeat, so part of the load time is "
        "waiting. Shortest paths look at most 30 steps far."
    )

    def convert(self, people, knows, folder):
        folder.chmod(0o755)
        self.files = folder
        for source in (people, knows):
            (folder / source.name).write_bytes(source.read_bytes())
            (folder / source.name).chmod(0o644)
        (folder / "import.yaml").write_text(IMPORT)
        (folder / "import.yaml").chmod(0o644)
        return folder / people.name, folder / knows.name

    def service(self, kind: str, *flags: str, ports: tuple[int, ...] = ()):
        alias = f"{kind}0"
        options = ["--network", self.network, "--network-alias", alias, *PROCESSORS]
        command = ("--meta_server_addrs=metad0:9559", f"--local_ip={alias}", *flags)
        image = f"vesoft/nebula-{kind}:v{VERSION}@sha256:{DIGESTS[kind]}"
        return container(image, *options, ports=ports, command=command, memory=MEMORY[kind])

    @contextmanager
    def running(self, folder, synced):
        self.network = f"{LABEL}-nebula"
        flags = ["--rocksdb_wal_sync=true"] if synced else []
        docker("network", "create", "--label", LABEL, self.network)
        try:
            with self.service("metad", ports=(19559,)) as self.meta:
                status = f"http://127.0.0.1:{port_of(self.meta, 19559)}/status"
                # The other services give up if the meta service is not yet listening.
                wait_until(lambda: b"running" in urllib.request.urlopen(status).read(), 90)
                with (
                    self.service("storaged", *flags, ports=(19779,)) as self.storage,
                    self.service("graphd", ports=(9669,)) as graph,
                ):
                    self.port = port_of(graph, 9669)
                    wait_until(lambda: Graph(self.port).rows("YIELD 1") == [[1]], 120)
                    client = Graph(self.port)
                    client.rows('ADD HOSTS "storaged0":9779')
                    wait_until(
                        lambda: any("ONLINE" in row for row in client.rows("SHOW HOSTS")), 90
                    )
                    client.close()
                    # The storage service answers HTTP only once it is part of the cluster.
                    url = f"http://127.0.0.1:{port_of(self.storage, 19779)}/flags"
                    wait_until(lambda: urllib.request.urlopen(url).status == 200, 90)
                    found = urllib.request.urlopen(url).read().decode().split()
                    assert f"rocksdb_wal_sync={int(synced)}" in found, "the setting did not apply"
                    yield
        finally:
            docker("network", "rm", self.network)

    def load(self, people, knows):
        client = Graph(self.port)

        def done(statement: str) -> bool:
            client.rows(statement)  # raises until the services have heard of the schema
            return True

        client.rows("CREATE SPACE people(vid_type=INT64)")
        for statement in SCHEMA:
            wait_until(lambda statement=statement: done(statement), 90)
        # Every partition needs a leader, and the storage service the schema, before the import.
        wait_until(lambda: client.rows("SHOW HOSTS")[0][3] == PARTITIONS, 90)
        probe = 'INSERT VERTEX Person(name, age, city) VALUES 0:("", 0, ""); '
        wait_until(lambda: done(probe + "INSERT EDGE KNOWS(since) VALUES 0->0:(0)"), 90)
        wait_until(lambda: client.rows("LOOKUP ON Person YIELD id(vertex)") == [[0]], 90)
        client.rows("DELETE VERTEX 0 WITH EDGE")
        docker(
            "run", "--rm", "--label", LABEL, "--network", self.network,
            "-v", f"{self.files}:/data:ro", IMPORTER, "--config", "/data/import.yaml",
        )  # fmt: skip
        client.close()

    def connect(self):
        return Graph(self.port).use()

    def disk(self):
        """After a flush, which moves what is in memory into files."""
        client = Graph(self.port).use()
        [[job]] = client.rows("SUBMIT JOB FLUSH")
        wait_until(lambda: client.rows(f"SHOW JOB {job}")[0][2] == "FINISHED", 120)
        client.close()
        total = 0
        for box, folder in ((self.meta, "meta"), (self.storage, "storage")):
            found = docker("exec", box, "du", "-sk", f"/usr/local/nebula/data/{folder}")
            total += int(found.split()[0]) * 1024
        return total


SYSTEM = NebulaGraph
