# /// script
# requires-python = ">=3.12"
# dependencies = ["python-arango==8.3.8"]
# ///
"""ArangoDB, with its queries written in AQL."""

from contextlib import contextmanager

from arango import ArangoClient
from arango.exceptions import AQLQueryExecuteError

from bench.system import (
    LABEL,
    Client,
    Retry,
    System,
    Unsupported,
    container,
    docker,
    port_of,
    rows_of,
    size_inside,
    with_header,
)
from probes.common import wait_until

PASSWORD = "benchmark"
CONFLICT = 1200  # the server's error number for a write-write conflict

TOTALS = """
LET people = FIRST(FOR p IN Person
    COLLECT AGGREGATE n = COUNT(1), ages = SUM(p.age) RETURN [n, ages])
LET knows = FIRST(FOR k IN KNOWS
    COLLECT AGGREGATE n = COUNT(1), years = SUM(k.since) RETURN [n, years])
RETURN APPEND(people, knows)
"""
LOOKUP = "FOR p IN Person FILTER p.id == @id RETURN [p.name, p.age, p.city]"
# A breadth-first search that visits every person once, so each is counted once.
WITHIN = """
FOR a IN Person FILTER a.id == @id
    FOR b IN 1..{steps} OUTBOUND a KNOWS OPTIONS {{order: "bfs", uniqueVertices: "global"}}
        FILTER b.id != @id
        COLLECT AGGREGATE n = COUNT(1), total = SUM(b.id)
        RETURN [n, total]
"""
BY_CITY = """
FOR p IN Person FILTER p.age >= @low AND p.age < @high
    COLLECT city = p.city AGGREGATE n = COUNT(1), ages = SUM(p.age)
    SORT city
    RETURN [city, n, ages]
"""
# The vertices of one shortest path, which are one more than its steps. No path, no vertices.
DISTANCE = """
FOR a IN Person FILTER a.id == @source
    FOR b IN Person FILTER b.id == @target
        LET path = (FOR v IN OUTBOUND SHORTEST_PATH a TO b KNOWS RETURN 1)
        FILTER LENGTH(path) > 0
        RETURN LENGTH(path) - 1
"""
ADD = """
FOR friend IN Person FILTER friend.id == row.friend
    INSERT {_key: TO_STRING(row.id), id: row.id, name: row.name, age: row.age, city: row.city}
        INTO Person
    INSERT {_from: NEW._id, _to: friend._id, since: row.since} INTO KNOWS
"""
# The index is an inverted file, and nProbe is how many of its lists a search reads.
NEAR = """
FOR p IN Person
    SORT APPROX_NEAR_COSINE(p.vector, @vector, {nProbe: @width}) DESC
    LIMIT 10
"""
NEAREST = NEAR + "RETURN p.id"
NEAREST_KNOWN = f"""
LET near = ({NEAR} RETURN p)
LET known = (FOR p IN near FOR f IN OUTBOUND p KNOWS RETURN DISTINCT f.id)
RETURN [near[*].id, LENGTH(known), SUM(known)]
"""
KNOWN_NEAREST = """
FOR a IN Person FILTER a.id == @id
    FOR b IN 1..2 OUTBOUND a KNOWS OPTIONS {order: "bfs", uniqueVertices: "global"}
        FILTER b.id != @id
        SORT COSINE_SIMILARITY(b.vector, @vector) DESC
        LIMIT 10
        RETURN b.id
"""

# The questions of bench/pokec.py. A traversal uses no edge twice on one path, as asked.
PERSON = "[n.id, n.name, n.age, n.city]"
ONE = "FOR n IN Person FILTER n.id == @id"
FROM = "FOR a IN Person FILTER a.id == @id"
ENDS = "FOR a IN Person FILTER a.id == @source FOR b IN Person FILTER b.id == @target"
AGES = "COLLECT age = n.age WITH COUNT INTO people RETURN [age, people]"
POKEC = {
    "person": f"{ONE} RETURN {PERSON}",
    # A filter already comes after the loop that names all people, so there is no other way.
    "person_later": f"{ONE} RETURN {PERSON}",
    "any_friend": f"{FROM} FOR n IN OUTBOUND a KNOWS LIMIT 1 RETURN {PERSON}",
    "ages": f"FOR n IN Person {AGES}",
    "ages_adults": f"FOR n IN Person FILTER n.age >= 18 {AGES}",
    "ages_distinct": "FOR n IN Person COLLECT AGGREGATE ages = COUNT_DISTINCT(n.age) RETURN [ages]",
    "count": "FOR n IN Person COLLECT AGGREGATE people = COUNT(1), "
    "aged = SUM(n.age == null ? 0 : 1) RETURN [people, aged]",
    "age_range": "FOR n IN Person COLLECT AGGREGATE low = MIN(n.age), high = MAX(n.age), "
    "mean = AVERAGE(n.age) RETURN [low, high, mean]",
    "mutual": f"{ONE} FOR m, one IN OUTBOUND n KNOWS "
    "FOR two IN KNOWS FILTER two._from == m._id AND two._to == n._id "
    "RETURN [one.since, m.id, two.since]",
    "pattern": f"{FROM} FOR end, edge, path IN 3..3 OUTBOUND a KNOWS "
    "FOR n, back IN INBOUND end KNOWS FILTER back._id NOT IN path.edges[*]._id "
    f"LIMIT 1 RETURN {PERSON}",
    # The vertices of one shortest path, which are at most one more than its steps.
    "path": f"{ENDS} "
    "LET ids = (FOR v IN OUTBOUND SHORTEST_PATH a TO b KNOWS RETURN v.id) "
    "FILTER LENGTH(ids) > 0 AND LENGTH(ids) <= 16 RETURN [ids]",
    # SHORTEST_PATH takes no filter. A breadth-first traversal does, and finds a shortest one.
    "path_adults": f"{ENDS} "
    'FOR v, edge, path IN 1..15 OUTBOUND a KNOWS OPTIONS {order: "bfs", uniqueVertices: "global"} '
    "FILTER path.vertices[*].age ALL >= 18 "
    "FILTER v._id == b._id LIMIT 1 RETURN [path.vertices[*].id]",
    "all_paths": f"{ENDS} "
    "FOR path IN OUTBOUND ALL_SHORTEST_PATHS a TO b KNOWS "
    "FILTER LENGTH(path.edges) <= 2 RETURN [path.vertices[*].id]",
    "add_person": "INSERT {id: @id} INTO Guest RETURN [NEW.id]",
    "add_friend": f"{ENDS} "
    "INSERT {_from: a._id, _to: b._id} INTO VISITS "
    "RETURN [a.id, PARSE_IDENTIFIER(NEW._id).collection, b.id]",
    "add_friend_only": f"{ENDS} INSERT {{_from: a._id, _to: b._id}} INTO CALLS",
    "change": f"{ONE} UPDATE n WITH {{extra: -1}} IN Person",
}
for steps in (1, 2, 3, 4):
    for adults in (False, True):
        name = f"exact_{steps}{'_adults' if adults else ''}"
        POKEC[name] = (
            f"{FROM} FOR n IN {steps}..{steps} OUTBOUND a KNOWS "
            f"{'FILTER n.age >= 18 ' if adults else ''}"
            f"RETURN {'DISTINCT ' if steps > 1 else ''}[n.id]"
        )
# A search that visits every person once would never come back to the first one, who belongs to
# the answer if a path returns to them. So these follow every path.
for name, steps, adults, returned in (
    ("up_to_2", 2, False, "[n.id]"),
    ("up_to_2_adults", 2, True, "[n.id]"),
    ("up_to_2_details", 2, False, PERSON),
    ("up_to_2_adults_details", 2, True, PERSON),
    ("up_to_3_adults_details", 3, True, PERSON),
    ("up_to_4_adults_details", 4, True, PERSON),
):
    POKEC[name] = (
        f"{FROM} FOR n IN 1..{steps} OUTBOUND a KNOWS "
        f"{'FILTER n.age >= 18 ' if adults else ''}RETURN DISTINCT {returned}"
    )
# A document is in exactly one collection, and a query has to name the collections that it reads.
NO_BARE_NODE = Unsupported("Every node is in a collection, which is its label, so none is without.")
ONE_LABEL = Unsupported("A node has exactly one label here, its collection, and this needs seven.")
POKEC |= {
    "add_empty": NO_BARE_NODE,
    "add_pattern": NO_BARE_NODE,
    "add_big": ONE_LABEL,
    "add_100_big": ONE_LABEL,
    "change_any": Unsupported("A query has to name the collection that it searches."),
}
POKEC_PROOFS = {
    "add_person": "FOR n IN Guest COLLECT AGGREGATE c = COUNT(1), s = SUM(n.id) RETURN [c, s]",
    "add_friend": "FOR e IN VISITS COLLECT AGGREGATE c = COUNT(1), "
    "a = SUM(DOCUMENT(e._from).id), b = SUM(DOCUMENT(e._to).id) RETURN [c, a, b]",
    "add_friend_only": "FOR e IN CALLS COLLECT AGGREGATE c = COUNT(1), "
    "a = SUM(DOCUMENT(e._from).id), b = SUM(DOCUMENT(e._to).id) RETURN [c, a, b]",
    "change": "FOR n IN Person FILTER n.extra == -1 "
    "COLLECT AGGREGATE c = COUNT(1), s = SUM(n.id) RETURN [c, s]",
}


def database(port: int):
    # The watcher stops slow requests, so the client's own limit is set above its limits.
    client = ArangoClient(hosts=f"http://127.0.0.1:{port}", request_timeout=1300)
    return client, client.db("_system", username="root", password=PASSWORD)


class Connection(Client):
    def __init__(self, port: int):
        self.client, self.db = database(port)

    def rows(self, query: str, **parameters) -> list:
        return list(self.db.aql.execute(query, bind_vars=parameters))

    def totals(self):
        [totals] = self.rows(TOTALS)
        return totals

    def lookup(self, id):
        [row] = self.rows(LOOKUP, id=id)
        return row

    def within(self, id, steps):
        [[count, total]] = self.rows(WITHIN.format(steps=steps), id=id)
        return [count, total or 0]

    def by_city(self, low, high):
        return self.rows(BY_CITY, low=low, high=high)

    def distance(self, source, target):
        found = self.rows(DISTANCE, source=source, target=target)
        return found[0] if found else None

    def write(self, query: str, **parameters) -> None:
        try:
            self.rows(query, **parameters)
        except AQLQueryExecuteError as error:
            if error.error_code == CONFLICT:
                raise Retry from error
            raise

    def write_one(self, row):
        self.write("LET row = @row" + ADD, row=row)

    def write_many(self, rows):
        self.write("FOR row IN @rows" + ADD, rows=rows)

    def nearest(self, vector, width):
        return self.rows(NEAREST, vector=vector, width=width)

    def nearest_known(self, vector, width):
        [row] = self.rows(NEAREST_KNOWN, vector=vector, width=width)
        return row

    def known_nearest(self, id, vector):
        return self.rows(KNOWN_NEAREST, id=id, vector=vector)

    def pokec(self, id, given):
        query = POKEC[id]
        if isinstance(query, Unsupported):
            raise query
        return self.rows(query, **given)

    def pokec_proof(self, id):
        if isinstance(query := POKEC[id], Unsupported):
            raise query
        return self.rows(POKEC_PROOFS[id])[0]

    def close(self) -> None:
        self.client.close()


class ArangoDB(System):
    name = "ArangoDB"
    version = "4.0.0"
    kind = "server"
    client = "HTTP, python-arango 8.3.8"
    loader = "arangoimport, then a persistent index on id"
    defaults = "Commits are confirmed before they reach the disk, which follows within 100 ms."
    sync = "option"
    synced = "The collections are created with waitForSync."
    width = 1
    narrowest = 1  # nProbe counts lists, not people
    vectors = (
        "IVF with Flat storage, nLists 4 times the square root of the number of people, "
        "25 training iterations and nProbe 1, the defaults"
    )

    def convert(self, people, knows, folder):
        # A document's key is how edges refer to it. It is the id, written a second time.
        folder.chmod(0o755)
        self.files = folder
        keyed = folder / "people.csv"
        with people.open() as old, keyed.open("w") as new:
            next(old)
            new.write("_key,id,name,age,city\n")
            new.writelines(f"{line.split(',', 1)[0]},{line}" for line in old)
        keyed.chmod(0o644)
        return keyed, with_header(knows, folder / "knows.csv", "_from,_to,since")

    @contextmanager
    def running(self, folder, synced):
        self.synced_now = synced
        options = ["-e", f"ARANGO_ROOT_PASSWORD={PASSWORD}"]
        with container(f"arangodb/core:{self.version}", *options, ports=(8529,)) as self.box:
            self.port = port_of(self.box, 8529)
            wait_until(lambda: database(self.port)[1].version() == self.version, 120)
            yield

    def import_file(self, file, collection: str, *options: str) -> None:
        """Runs arangoimport from the client tools image, on the server's network."""
        output = docker(
            "run", "--rm", "--label", LABEL, "--network", f"container:{self.box}",
            "-v", f"{self.files}:/files:ro", f"arangodb/client-tools:{self.version}",
            "arangoimport", "--server.password", PASSWORD, "--type", "csv",
            "--file", f"/files/{file.name}", "--collection", collection, *options,
        )  # fmt: skip
        assert ["warnings/errors:", "0"] in map(str.split, output.splitlines()), output[-2000:]

    def load(self, people, knows):
        db = database(self.port)[1]
        for name, edge in (("Person", False), ("KNOWS", True)):
            db.create_collection(name, edge=edge, sync=self.synced_now)
            assert db.collection(name).properties()["sync"] is self.synced_now
        # Without the datatype options, numbers in the key columns would not stay strings.
        self.import_file(
            people, "Person", "--datatype", "_key=string", "--datatype", "name=string",
            "--datatype", "city=string",
        )  # fmt: skip
        self.import_file(
            knows, "KNOWS", "--datatype", "_from=string", "--datatype", "_to=string",
            "--from-collection-prefix", "Person", "--to-collection-prefix", "Person",
        )  # fmt: skip
        index = {"type": "persistent", "fields": ["id"], "unique": True}
        db.collection("Person").add_index(index)

    def add_vectors(self, vectors):
        db = database(self.port)[1]
        for rows in rows_of(vectors, 1000):
            db.aql.execute(
                "FOR row IN @rows UPDATE TO_STRING(row.id) WITH {vector: row.vector} IN Person",
                bind_vars={"rows": rows},
            )
        # The index is trained on the vectors that are there, so it is made after them. Without
        # inBackground, the request returns when the index is built.
        params = {"metric": "cosine", "dimension": 128}
        index = {"type": "vector", "fields": ["vector"], "params": params}
        made = db.collection("Person").add_index(index, formatter=False)
        assert made.get("trainingState") == "ready", made

    def prepare_writes(self):
        db = database(self.port)[1]
        for name, edge in (("Guest", False), ("VISITS", True), ("CALLS", True)):
            db.create_collection(name, edge=edge, sync=self.synced_now)

    def connect(self):
        return Connection(self.port)

    def disk(self):
        database(self.port)[1].wal.flush(sync=True)
        return size_inside(self.box, "/var/lib/arangodb4")


SYSTEM = ArangoDB
