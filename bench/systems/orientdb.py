# /// script
# requires-python = ">=3.12"
# dependencies = ["requests==2.34.2"]
# ///
"""OrientDB, run as a server, with its queries written in OrientDB SQL."""

import json
import re
from contextlib import contextmanager

import requests

from bench.system import Client, Retry, System, container, docker, port_of, size_inside
from probes.common import wait_until

LOGIN = ("root", "benchmark")
DATABASE = "people"
STORE = f"/orientdb/databases/{DATABASE}"

TOTALS_PEOPLE = "SELECT count(*) AS n, sum(age) AS total FROM Person"
# The years of a million relationships add up to more than an integer holds.
TOTALS_KNOWS = "SELECT count(*) AS n, sum(since.asLong()) AS total FROM KNOWS"
LOOKUP = "SELECT name, age, city FROM Person WHERE id = :id"
# The documented MATCH pattern, repeated up to a depth. DISTINCT counts each person once.
WITHIN = """SELECT count(*) AS n, sum(id) AS total FROM (
    MATCH {{class: Person, where: (id = :id)}}.out('KNOWS')
        {{as: b, while: ($depth < {steps}), where: ($depth > 0 AND id <> :id)}}
    RETURN DISTINCT b.id AS id
)"""
BY_CITY = """SELECT city, count(*) AS n, sum(age) AS total FROM Person
    WHERE age >= :low AND age < :high GROUP BY city ORDER BY city"""
# The function gives the vertices of one shortest path, or none.
DISTANCE = """SELECT path.size() - 1 AS steps FROM (
    SELECT shortestPath(
        (SELECT FROM Person WHERE id = :source),
        (SELECT FROM Person WHERE id = :target),
        'OUT', 'KNOWS') AS path
) WHERE path.size() > 0"""
# Scripts take their parameters by position.
ADD_ONE = [
    "BEGIN",
    "LET person = CREATE VERTEX Person SET id = ?, name = ?, age = ?, city = ?",
    "CREATE EDGE KNOWS FROM $person TO (SELECT FROM Person WHERE id = ?) SET since = ?",
    "COMMIT",
]
ADD_MANY = [
    "BEGIN",
    "FOREACH ($row IN ?) {",
    "LET person = CREATE VERTEX Person"
    " SET id = $row.id, name = $row.name, age = $row.age, city = $row.city;",
    "CREATE EDGE KNOWS FROM $person TO (SELECT FROM Person WHERE id = $row.friend)"
    " SET since = $row.since;",
    "}",
    "COMMIT",
]

# The questions of bench/pokec.py. A query answers with the columns in the order of its aliases.
PERSON = "SELECT id, name, age, city FROM Person"
FROM = "class: Person, where: (id = :id)"
FOUND = "id AS id, name AS name, age AS age, city AS city"
ENDS = (
    "(SELECT FROM Person WHERE id = :source), (SELECT FROM Person WHERE id = :target), "
    "'OUT', 'KNOWS', {'maxDepth': 15}"
)
SHORTEST = f"SELECT path.id AS ids FROM (SELECT shortestPath({ENDS}) AS path) WHERE path.size() > 0"


def exact(steps: int, adults: bool) -> str:
    """A MATCH pattern may use an edge twice, so hops that could be the same one are compared."""
    names = [f"e{hop}" for hop in range(1, steps + 1)]
    hops = "".join(f".outE('KNOWS') {{as: {name}}}.inV()" for name in names)
    returned = ", ".join(f"{name}.@rid AS {name}" for name in names) if steps > 2 else ""
    last = " {as: n, where: (age >= 18)}" if adults else " {as: n}"
    match = f"MATCH {{{FROM}}}{hops}{last} RETURN {returned + ', ' if returned else ''}n.id AS id"
    apart = [(1, 3)] * (steps >= 3) + [(2, 4), (1, 4)] * (steps >= 4)
    where = " AND ".join(f"e{one} <> e{other}" for one, other in apart)
    columns = f"SELECT {'DISTINCT ' if steps > 1 else ''}id FROM ({match})"
    return f"{columns} WHERE {where}" if where else columns


def up_to(steps: int, adults: bool, details: bool) -> str:
    only = " AND age >= 18" if adults else ""
    returned = "n.id AS id, n.name AS name, n.age AS age, n.city AS city"
    return (
        f"MATCH {{{FROM}}}.out('KNOWS') {{as: n, while: ($depth < {steps}), "
        f"where: ($depth > 0{only})}} "
        f"RETURN DISTINCT {returned if details else 'n.id AS id'}"
    )


POKEC = {
    "person": f"{PERSON} WHERE id = :id",
    "person_later": "SELECT id, name, age, city FROM (SELECT FROM Person) WHERE id = :id",
    "any_friend": "SELECT id, name, age, city FROM "
    "(SELECT expand(out('KNOWS')) FROM Person WHERE id = :id) LIMIT 1",
    "ages": "SELECT age, count(*) AS n FROM Person GROUP BY age",
    "ages_adults": "SELECT age, count(*) AS n FROM Person WHERE age >= 18 GROUP BY age",
    "ages_distinct": "SELECT count(*) AS n FROM (SELECT age FROM Person GROUP BY age)",
    "count": "SELECT count(*) AS n, count(age) AS aged FROM V",
    # The average of whole numbers is a whole number, unless they are converted.
    "age_range": "SELECT min(age) AS low, max(age) AS high, avg(age.convert('DOUBLE')) AS mean "
    "FROM Person",
    "mutual": f"MATCH {{{FROM}, as: n}}.outE('KNOWS') {{as: one}}.inV() {{as: m}}"
    ".outE('KNOWS') {as: two}.inV() {where: (id = :id)} "
    "RETURN one.since AS first, m.id AS id, two.since AS second",
    "pattern": f"SELECT id, name, age, city FROM (MATCH {{{FROM}}}"
    ".outE('KNOWS') {as: e1}.inV().outE('KNOWS') {as: e2}.inV().outE('KNOWS') {as: e3}.inV()"
    ".inE('KNOWS') {as: e4}.outV() {as: n} "
    "RETURN e1.@rid AS e1, e2.@rid AS e2, e3.@rid AS e3, e4.@rid AS e4, "
    f"n.{FOUND.replace(', ', ', n.')}) "
    "WHERE e1 <> e3 AND e4 <> e1 AND e4 <> e2 AND e4 <> e3 LIMIT 1",
    "path": SHORTEST,
    # shortestPath() takes no condition on the people. A breadth-first TRAVERSE does, visits
    # every person once, and knows the path by which it came.
    "path_adults": "SELECT $path.id AS ids FROM (TRAVERSE out('KNOWS') "
    "FROM (SELECT FROM Person WHERE id = :source) MAXDEPTH 15 WHILE age >= 18 "
    "STRATEGY BREADTH_FIRST) WHERE id = :target LIMIT 1",
    # There is no function for all shortest paths. Those of one step and of two are matched.
    "all_paths": "SELECT expand($all) "
    "LET $one = (MATCH {class: Person, as: a, where: (id = :source)}"
    ".out('KNOWS') {class: Person, as: b, where: (id = :target)} "
    "RETURN [a.id, b.id] AS ids), "
    "$two = (MATCH {class: Person, as: a, where: (id = :source)}.out('KNOWS') {as: m}"
    ".out('KNOWS') {class: Person, as: b, where: (id = :target)}, "
    "NOT {as: a}.out('KNOWS') {as: b} RETURN [a.id, m.id, b.id] AS ids), "
    "$all = unionall($one, $two)",
    "add_person": "CREATE VERTEX Guest SET id = :id",
    "add_empty": "CREATE VERTEX V",
    "change": "UPDATE Person SET extra = -1 WHERE id = :id",
    # V is the class of all vertices. It has no index on the id.
    "change_any": "UPDATE V SET extra = -1 WHERE id = :id",
}
for steps in (1, 2, 3, 4):
    POKEC[f"exact_{steps}"] = exact(steps, False)
    POKEC[f"exact_{steps}_adults"] = exact(steps, True)
for steps, adults, details in (
    *((2, adults, details) for details in (False, True) for adults in (False, True)),
    (3, True, True),
    (4, True, True),
):
    suffix = f"{'_adults' if adults else ''}{'_details' if details else ''}"
    POKEC[f"up_to_{steps}{suffix}"] = up_to(steps, adults, details)

# A vertex has one class, which can have several superclasses. A vertex of Big is also an L1 to L7.
BIG = (
    "SET p1 = true, p2 = 42, p3 = 'A text that is somewhat longer than the other one', "
    "p4 = 'A short text', p5 = 234.434, p6 = 11.11, p7 = false"
)
PAIR = "(SELECT FROM Person WHERE id = ?)"
# Scripts for what takes more than one statement, or uses two parameters in one of them.
SCRIPTS = {
    "add_big": ([f"CREATE VERTEX Big {BIG}"], ()),
    "add_100_big": (
        ["BEGIN", "FOREACH ($i IN ?) {", f"CREATE VERTEX Big {BIG};", "}", "COMMIT"],
        (),
    ),
    "add_friend": (
        [
            "BEGIN",
            f"LET made = CREATE EDGE VISITS FROM {PAIR} TO {PAIR}",
            "COMMIT",
            "SELECT out.id AS source, @class AS type, in.id AS target FROM $made",
        ],
        ("source", "target"),
    ),
    "add_friend_only": ([f"CREATE EDGE CALLS FROM {PAIR} TO {PAIR}"], ("source", "target")),
    "add_pattern": (
        [
            "BEGIN",
            "LET one = CREATE VERTEX V",
            "LET other = CREATE VERTEX V",
            "CREATE EDGE MEETS FROM $one TO $other",
            "COMMIT",
        ],
        (),
    ),
}
ENDS_SUMS = "SELECT count(*) AS n, sum(out.id) AS source, sum(in.id) AS target FROM"
POKEC_PROOFS = {
    "add_person": "SELECT count(*) AS n, sum(id) AS total FROM Guest",
    "add_empty": "SELECT count(*) AS n FROM V",
    "add_big": "SELECT count(*) AS n, sum(p2) AS total FROM L1 WHERE @this INSTANCEOF 'L7'",
    "add_friend": f"{ENDS_SUMS} VISITS",
    "add_friend_only": f"{ENDS_SUMS} CALLS",
    "add_pattern": "SELECT count(*) AS n FROM MEETS",
    "change": "SELECT count(*) AS n, sum(id) AS total FROM Person WHERE extra = -1",
}
POKEC_PROOFS |= {"add_100_big": POKEC_PROOFS["add_big"], "change_any": POKEC_PROOFS["change"]}


class Session(Client):
    def __init__(self, address: str):
        self.address = address
        self.session = requests.Session()
        self.session.auth = LOGIN

    def post(self, path: str, body: dict) -> list:
        reply = self.session.post(f"{self.address}/{path}", json=body, timeout=1300)
        if not reply.ok:
            # Another transaction changed the same record first, and the client is to retry.
            if "OConcurrentModificationException" in reply.text:
                raise Retry(reply.text[:200])
            raise RuntimeError(f"{reply.status_code} {reply.text[:1000]}")
        return reply.json()["result"]

    def rows(self, query: str, **parameters) -> list[dict]:
        body = {"command": query, "parameters": parameters, "returnExecutionPlan": False}
        return self.post(f"command/{DATABASE}/sql", body)

    def script(self, lines: list[str], parameters: list) -> list[dict]:
        operation = {"type": "script", "language": "sql", "script": lines, "parameters": parameters}
        return self.post(f"batch/{DATABASE}", {"transaction": False, "operations": [operation]})

    def totals(self):
        [people], [knows] = self.rows(TOTALS_PEOPLE), self.rows(TOTALS_KNOWS)
        return [people["n"], people["total"], knows["n"], knows["total"]]

    def lookup(self, id):
        [row] = self.rows(LOOKUP, id=id)
        return [row["name"], row["age"], row["city"]]

    def within(self, id, steps):
        found = self.rows(WITHIN.format(steps=steps), id=id)
        # Counting nothing gives no row, or a row without a sum.
        return [found[0]["n"], found[0].get("total") or 0] if found else [0, 0]

    def by_city(self, low, high):
        found = self.rows(BY_CITY, low=low, high=high)
        return [[row["city"], row["n"], row["total"]] for row in found]

    def distance(self, source, target):
        found = self.rows(DISTANCE, source=source, target=target)
        return found[0]["steps"] if found else None

    def write_one(self, row):
        values = [row[key] for key in ("id", "name", "age", "city", "friend", "since")]
        self.script(ADD_ONE, values)

    def write_many(self, rows):
        self.script(ADD_MANY, [rows])

    def pokec(self, id, given):
        if id in SCRIPTS:
            lines, names = SCRIPTS[id]
            parameters = [given[name] for name in names]
            if id == "add_100_big":
                parameters = [list(range(100))]
            found = self.script(lines, parameters)
            if id != "add_friend":
                return []
        else:
            found = self.rows(POKEC[id], **given)
        if id == "add_person":
            return [[row["id"]] for row in found]
        # Rows are maps. The names of the columns are in the order that the checks expect.
        return [[value for key, value in row.items() if not key.startswith("@")] for row in found]

    def pokec_proof(self, id):
        query = POKEC_PROOFS[id]
        # Counting nothing gives no row, and a sum of nothing is left out of it.
        found = self.rows(query)
        columns = re.findall(r" AS (\w+)", query)
        return [found[0].get(name, 0) if found else 0 for name in columns]

    def close(self) -> None:
        self.session.close()


def etl(file: str, columns: list[str], transformer: dict) -> str:
    """A configuration for the ETL tool that loads one CSV file into the database."""
    loader = {
        "dbURL": f"plocal:{STORE}",
        "dbType": "graph",
        "classes": [{"name": "Person", "extends": "V"}, {"name": "KNOWS", "extends": "E"}],
        "indexes": [{"class": "Person", "fields": ["id:long"], "type": "UNIQUE"}],
    }
    return json.dumps(
        {
            "source": {"file": {"path": f"/files/{file}"}},
            "extractor": {"csv": {"columnsOnFirstLine": True, "columns": columns}},
            "transformers": [transformer],
            "loader": {"orientdb": loader},
        }
    )


class OrientDB(System):
    name = "OrientDB"
    version = "3.2.59"
    kind = "server"
    client = "HTTP API, requests 2.34.2 for Python"
    loader = "the ETL tool, run before the server starts, with a unique index on id"
    defaults = "The write-ahead log is flushed about once a second, not before each confirmation."
    sync = "none"
    synced = "There is no setting that flushes the write-ahead log at each commit."

    def convert(self, people, knows, folder):
        folder.chmod(0o755)
        self.files = folder
        person = ["id:long", "name:string", "age:integer", "city:string"]
        edge = (
            "CREATE EDGE KNOWS FROM (SELECT FROM Person WHERE id = ${input.source})"
            " TO (SELECT FROM Person WHERE id = ${input.target}) SET since = ${input.since}"
        )
        files = {
            "people.csv": people.read_text(),
            "knows.csv": knows.read_text(),
            "people.json": etl("people.csv", person, {"vertex": {"class": "Person"}}),
            "knows.json": etl(
                "knows.csv",
                ["source:long", "target:long", "since:integer"],
                {"command": {"command": edge, "output": "edge"}},
            ),
        }
        for name, text in files.items():
            (folder / name).write_text(text)
            (folder / name).chmod(0o644)
        return folder / "people.json", folder / "knows.json"

    @contextmanager
    def running(self, folder, synced):
        options = ["-v", f"{self.files}:/files:ro", "-e", f"ORIENTDB_ROOT_PASSWORD={LOGIN[1]}"]
        # The ETL tool opens the database itself, so the server starts afterwards.
        waiting = ("bash", "-c", "until [ -e /tmp/loaded ]; do sleep 0.05; done; exec server.sh")
        image = f"orientdb:{self.version}"
        with container(image, *options, ports=(2480,), command=waiting) as self.box:
            yield

    def load(self, people, knows):
        for config in (people, knows):
            docker("exec", self.box, "/orientdb/bin/oetl.sh", f"/files/{config.name}")
        docker("exec", self.box, "touch", "/tmp/loaded")
        self.address = f"http://127.0.0.1:{port_of(self.box, 2480)}"
        ready = f"{self.address}/database/{DATABASE}"
        wait_until(lambda: requests.get(ready, auth=LOGIN, timeout=60).ok, 180)

    def prepare_writes(self):
        session = self.connect()
        for name in ("Guest", *(f"L{number}" for number in range(1, 8))):
            session.rows(f"CREATE CLASS {name} EXTENDS V")
        session.rows("CREATE CLASS Big EXTENDS L1, L2, L3, L4, L5, L6, L7")
        for name in ("VISITS", "CALLS", "MEETS"):
            session.rows(f"CREATE CLASS {name} EXTENDS E")
        session.close()

    def connect(self):
        return Session(self.address)

    def disk(self):
        return size_inside(self.box, STORE)


SYSTEM = OrientDB
