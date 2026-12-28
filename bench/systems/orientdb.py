# /// script
# requires-python = ">=3.12"
# dependencies = ["requests==2.34.2"]
# ///
"""OrientDB, run as a server, with its queries written in OrientDB SQL."""

import json
from contextlib import contextmanager

import requests

from bench.system import Client, Retry, System, container, docker, port_of, size_inside
from probes.common import wait_until

LOGIN = ("root", "benchmark")
DATABASE = "people"
STORE = f"/orientdb/databases/{DATABASE}"

TOTALS_PEOPLE = "SELECT count(*) AS n, sum(age) AS total FROM Person"
TOTALS_KNOWS = "SELECT count(*) AS n, sum(since) AS total FROM KNOWS"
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

    def script(self, lines: list[str], parameters: list) -> None:
        operation = {"type": "script", "language": "sql", "script": lines, "parameters": parameters}
        self.post(f"batch/{DATABASE}", {"transaction": False, "operations": [operation]})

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

    def connect(self):
        return Session(self.address)

    def disk(self):
        return size_inside(self.box, STORE)


SYSTEM = OrientDB
