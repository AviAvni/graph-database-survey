# /// script
# requires-python = ">=3.12"
# dependencies = ["frogql==0.6.0"]
# ///
"""froGQL, as a library inside the program."""

import json
from contextlib import contextmanager

import frogql

from bench.system import Client, System, Turns, folder_size

# What the CSV importer reads. Its id column is not kept as a property, so the files get both.
IMPORT = {
    "files": [
        {
            "path": "Person.csv",
            "columns": {
                "vid": "INT64",
                "id": "INT64",
                "name": "STRING",
                "age": "INT64",
                "city": "STRING",
            },
        },
        {
            "path": "KNOWS.csv",
            "label": "KNOWS",
            "columns": {"SRC_ID": "INT64", "DST_ID": "INT64", "since": "INT64"},
        },
    ]
}


def literal(value: int | str) -> str:
    """froGQL has no query parameters, so values are written into the text."""
    if isinstance(value, int):
        return str(value)
    assert "'" not in value and "\\" not in value, value
    return f"'{value}'"


class Connection(Client):
    def __init__(self, store: str):
        self.connection = frogql.open(store)

    def rows(self, query: str) -> list[list]:
        return [list(row.values()) for row in self.connection.execute(query)]

    def totals(self):
        [people] = self.rows("MATCH (p:Person) RETURN COUNT(p), SUM(p.age)")
        [knows] = self.rows("MATCH (:Person)-[k:KNOWS]->(:Person) RETURN COUNT(k), SUM(k.since)")
        return [*people, *knows]

    def lookup(self, id):
        [row] = self.rows(f"MATCH (p:Person {{id: {id}}}) RETURN p.name, p.age, p.city")
        return row

    def within(self, id, steps):
        # Ids are unique, so the sum of the distinct ids is the sum over the distinct people.
        [[count, total]] = self.rows(
            f"MATCH (a:Person {{id: {id}}})-[:KNOWS]->{{1,{steps}}}(b:Person) WHERE b.id <> {id} "
            "RETURN COUNT(DISTINCT b), SUM(DISTINCT b.id)"
        )
        return [count, total or 0]

    def by_city(self, low, high):
        return self.rows(
            f"MATCH (p:Person) WHERE p.age >= {low} AND p.age < {high} "
            "RETURN p.city AS city, COUNT(p), SUM(p.age) GROUP BY city ORDER BY city"
        )

    def distance(self, source, target):
        # A shortest search starts from what an earlier MATCH has bound.
        found = self.rows(
            f"MATCH (a:Person {{id: {source}}}) MATCH (b:Person {{id: {target}}}) "
            "MATCH p = ANY SHORTEST (a)-[:KNOWS]->*(b) RETURN PATH_LENGTH(p)"
        )
        return found[0][0] if found else None

    def insert(self, row: dict) -> None:
        values = {key: literal(value) for key, value in row.items()}
        self.connection.execute(
            "MATCH (friend:Person {{id: {friend}}}) INSERT (:Person {{id: {id}, name: {name}, "
            "age: {age}, city: {city}}})-[:KNOWS {{since: {since}}}]->(friend)".format(**values)
        )

    def write_one(self, row):
        self.insert(row)
        self.connection.save()

    def write_many(self, rows):
        for row in rows:
            self.insert(row)
        self.connection.save()


class FroGQL(System):
    name = "froGQL"
    version = "0.6.0"
    kind = "embedded"
    client = "Python library, frogql 0.6.0, queries in GQL with the values in the text"
    loader = "import_csv, then open, which builds the indexes on unique properties"
    defaults = (
        "Changes are in memory until save(), which replaces the whole file without syncing it, so "
        "a power loss can lose saved changes."
    )
    sync = "none"
    synced = "There is no setting that syncs a save to disk."
    note = (
        "A transaction ends with save(), which writes the whole database again. The library "
        "allows a connection one thread, so the eight clients take turns. There is no UNWIND, so "
        "a batch is 1,000 INSERT statements and one save()."
    )

    def convert(self, people, knows, folder):
        with people.open() as source, (folder / "Person.csv").open("w") as target:
            next(source)
            target.write("vid,id,name,age,city\n")
            for line in source:
                target.write(f"{line.split(',', 1)[0]},{line}")
        with knows.open() as source, (folder / "KNOWS.csv").open("w") as target:
            next(source)
            target.write("SRC_ID,DST_ID,since\n")
            target.writelines(source)
        (folder / "spanner_import_config.json").write_text(json.dumps(IMPORT))
        return folder / "Person.csv", folder / "KNOWS.csv"

    @contextmanager
    def running(self, folder, synced):
        self.folder = folder
        self.store = str(folder / "people.gdb")
        yield

    def load(self, people, knows):
        frogql.import_csv(self.store, str(people.parent))
        self.main = Connection(self.store)
        indexes = self.main.rows("SHOW INDEXES")
        assert any("Person_id" in name for name, *_ in indexes), indexes

    def connect(self):
        return self.main

    @contextmanager
    def many_clients(self):
        shared = Turns(lambda: Connection(self.store))
        yield lambda: shared
        # A connection can only be dropped by its own thread.
        shared.thread.submit(setattr, shared, "client", None).result()
        self.main = Connection(self.store)  # to see what the other connection saved

    def disk(self):
        return folder_size(self.folder)


SYSTEM = FroGQL
