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

# The questions of bench/pokec.py. Ids go into GO, FETCH and FIND PATH through a pipe.
FROM = "YIELD $id AS id | GO {} FROM $-.id OVER KNOWS "
DETAILS = "id($$) AS id, $$.Person.name AS name, $$.Person.age AS age, $$.Person.city AS city"
PERSON = "id(n), n.Person.name, n.Person.age, n.Person.city"
ADULTS = "WHERE $$.Person.age >= 18 "
ENDS = "YIELD $source AS source, $target AS target | "
PATHS = "FIND SHORTEST PATH FROM $-.source TO $-.target OVER KNOWS UPTO {} STEPS "
IDS = "YIELD path AS p | YIELD [n IN nodes($-.p) | id(n)]"
POKEC = {
    "person": "YIELD $id AS id | FETCH PROP ON Person $-.id YIELD id(vertex), "
    "properties(vertex).name, properties(vertex).age, properties(vertex).city",
    "person_later": f"MATCH (n:Person) WITH n WHERE id(n) == $id RETURN {PERSON}",
    "any_friend": f"{FROM.format('1 STEPS')}YIELD {DETAILS} | LIMIT 1",
    "ages": "MATCH (n:Person) RETURN n.Person.age, count(*)",
    "ages_adults": "MATCH (n:Person) WHERE n.Person.age >= 18 RETURN n.Person.age, count(*)",
    "ages_distinct": "MATCH (n:Person) RETURN count(DISTINCT n.Person.age)",
    "count": "MATCH (n:Person) RETURN count(n), count(n.Person.age)",
    "age_range": "MATCH (n:Person) RETURN min(n.Person.age), max(n.Person.age), avg(n.Person.age)",
    "mutual": f"{FROM.format('1 STEPS')}YIELD id($$) AS other, properties(edge).since AS one "
    "| GO FROM $-.other OVER KNOWS WHERE id($$) == $id "
    "YIELD $-.one, $-.other, properties(edge).since",
    # MATCH, unlike GO, does not use a relationship twice on one path.
    "pattern": "MATCH (a:Person)-[:KNOWS]->()-[:KNOWS]->()-[:KNOWS]->()<-[:KNOWS]-(n:Person) "
    f"WHERE id(a) == $id RETURN {PERSON} LIMIT 1",
    "path": f"{ENDS}{PATHS.format(15)}{IDS} | LIMIT 1",
    "all_paths": f"{ENDS}{PATHS.format(2)}{IDS}",
    # FIND PATH takes conditions on relationships only, and shortestPath() in MATCH applies the
    # WHERE to the path that it has already found, which gives wrong answers. That leaves all
    # paths, the shortest first.
    "path_adults": "MATCH p = (a:Person)-[:KNOWS*..15]->(b:Person) "
    "WHERE id(a) == $source AND id(b) == $target AND all(n IN nodes(p) WHERE n.Person.age >= 18) "
    "RETURN [n IN nodes(p) | id(n)] AS ids, length(p) AS steps ORDER BY steps LIMIT 1",
    "change": "UPDATE VERTEX ON Person {id} SET extra = -1",
    "change_any": Unsupported("An update has to name the tag that it changes."),
    "add_pattern": Unsupported(
        "Every node needs a tag, and without transactions two nodes and a relationship cannot "
        "be added in one."
    ),
    "add_empty": Unsupported("Every node needs a tag, which is its label."),
    "add_100_big": Unsupported(
        "NebulaGraph has no transactions, so 100 nodes cannot be added in one."
    ),
}
for steps in (1, 2, 3, 4):
    for adults in (False, True):
        name = f"exact_{steps}{'_adults' if adults else ''}"
        if steps < 3:
            # On one or two steps no relationship can come twice, so GO means the same.
            only = ADULTS if adults else ""
            distinct = "DISTINCT " if steps > 1 else ""
            POKEC[name] = f"{FROM.format(f'{steps} STEPS')}{only}YIELD {distinct}id($$)"
        else:
            path = "()-[:KNOWS]->" * (steps - 1)
            only = " AND n.Person.age >= 18" if adults else ""
            POKEC[name] = (
                f"MATCH (a:Person)-[:KNOWS]->{path}(n:Person) WHERE id(a) == $id{only} "
                "RETURN DISTINCT id(n)"
            )
for steps, adults, details in (
    *((2, adults, details) for details in (False, True) for adults in (False, True)),
    (3, True, True),
    (4, True, True),
):
    name = f"up_to_{steps}{'_adults' if adults else ''}{'_details' if details else ''}"
    only = ADULTS if adults else ""
    returned = DETAILS if details else "id($$)"
    POKEC[name] = f"{FROM.format(f'1 TO {steps} STEPS')}{only}YIELD DISTINCT {returned}"

# New vertices need an id of their own, which the client gives. People have the ids below this.
NEW = 10**9
BIG_VALUES = (
    "true", "42", '"A text that is somewhat longer than the other one"', '"A short text"',
    "234.434", "11.11", "false",
)  # fmt: skip
BIG_TYPES = ("bool", "int", "string", "string", "double", "double", "bool")
BIG_TAGS = ", ".join(f"L{number}(p{number})" for number in range(1, 8))
BETWEEN = "MATCH (a:Person)-[e:{}]->(b:Person) RETURN count(e), sum(id(a)), sum(id(b))"
POKEC_PROOFS = {
    "add_person": "MATCH (n:Guest) RETURN count(n), sum(n.Guest.id)",
    "add_big": "MATCH (n:L1) WHERE n.L7.p7 == false RETURN count(n), sum(n.L2.p2)",
    "add_friend": BETWEEN.format("VISITS"),
    "add_friend_only": BETWEEN.format("CALLS"),
    "change": "MATCH (n:Person) WHERE n.Person.extra == -1 RETURN count(n), sum(id(n))",
}


class Graph(Client):
    def __init__(self, port: int):
        self.pool = ConnectionPool()
        assert self.pool.init([("127.0.0.1", port)], Config())
        self.added = 0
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

    def pokec(self, id, given):
        if id == "add_person":
            self.added += 1  # numbers repeat among the guests, so they cannot be vertex ids
            vid = NEW + self.added
            # Two statements in one request, which answers with what the second one finds.
            return self.rows(
                f"INSERT VERTEX Guest(id) VALUES {vid}:({given['id']}); "
                f"FETCH PROP ON Guest {vid} YIELD properties(vertex).id"
            )
        if id == "add_big":
            self.added += 1
            values = ", ".join(BIG_VALUES)
            vid = 2 * NEW + self.added
            return self.rows(f"INSERT VERTEX {BIG_TAGS} VALUES {vid}:({values})")
        if id == "add_friend":
            source, target = given["source"], given["target"]
            return self.rows(
                f"INSERT EDGE VISITS() VALUES {source}->{target}:(); "
                f"FETCH PROP ON VISITS {source}->{target} "
                "YIELD src(edge), type(edge), dst(edge)"
            )
        if id == "add_friend_only":
            return self.rows(f"INSERT EDGE CALLS() VALUES {given['source']}->{given['target']}:()")
        query = POKEC[id]
        if isinstance(query, Unsupported):
            raise query
        if id == "change":
            return self.rows(query.format(id=int(given["id"])))
        found = self.rows(query, **given)
        return [row[:1] for row in found] if id == "path_adults" else found

    def pokec_proof(self, id):
        if isinstance(query := POKEC.get(id), Unsupported):
            raise query
        return self.rows(POKEC_PROOFS[id])[0]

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

    def prepare_writes(self):
        client = self.connect()

        def done(statement: str) -> bool:
            client.rows(statement)  # raises until the services have heard of the schema
            return True

        big = [f"CREATE TAG L{n}(p{n} {kind})" for n, kind in enumerate(BIG_TYPES, 1)]
        statements = [
            "CREATE TAG Guest(id int)",
            *big,
            "CREATE EDGE VISITS()",
            "CREATE EDGE CALLS()",
            "ALTER TAG Person ADD (extra int NULL)",
            "CREATE TAG INDEX guest ON Guest()",
            "CREATE TAG INDEX big ON L1()",
        ]
        for statement in statements:
            wait_until(lambda statement=statement: done(statement), 90)
        # Each service learns of the schema at its next heartbeat. A vertex and edges that use
        # all of it, and are removed again, show that they all have.
        tags = f"Guest(id), {BIG_TAGS}, Person(name, age, city, extra)"
        values = ", ".join(("0", *BIG_VALUES, '""', "0", '""', "0"))
        for statement in (
            f"INSERT VERTEX {tags} VALUES 0:({values})",
            "INSERT EDGE VISITS() VALUES 0->0:()",
            "INSERT EDGE CALLS() VALUES 0->0:()",
            "MATCH (n:Guest) RETURN count(n)",
            "MATCH (n:L1) RETURN count(n)",
        ):
            wait_until(lambda statement=statement: done(statement), 90)
        client.rows("DELETE VERTEX 0 WITH EDGE")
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
