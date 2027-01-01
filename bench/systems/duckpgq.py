# /// script
# requires-python = ">=3.12"
# dependencies = ["duckdb==2.0.1"]
# ///
"""DuckPGQ, a community extension of DuckDB, which is a library inside the program."""

import gzip
import platform
from contextlib import contextmanager

import duckdb

from bench.system import Client, Retry, System, Unsupported, folder_size
from probes.common import download

# The extension 1.0.0 as built for DuckDB 2.0.1. DuckDB reports it by this commit.
BUILDS = {
    "x86_64": ("amd64", "5d52e864e3fbf65616998078812d1f72cfe41d675d9318daa488cfe2ab71ea8e"),
    "aarch64": ("arm64", "c4b8ddc2d68f637379f455dd1b50e6213852d765d04677b925a8e1ad854e0286"),
}
COMMIT = "7e300af593"

# The traversals and shortest paths are SQL/PGQ. The rest is SQL on the same tables, which is how
# DuckPGQ is meant to be used.
NEIGHBOURS = "(a:Person WHERE a.id = $id)-[k:knows]->(b:Person)"
REACHED = (
    "SELECT count(*), sum(id) FROM (SELECT DISTINCT id FROM GRAPH_TABLE "
    "(people MATCH {} COLUMNS (b.id)) WHERE id <> $id)"
)
STEPS = {1: REACHED.format(NEIGHBOURS)} | {
    steps: REACHED.format(
        f"p = ANY SHORTEST (a:Person WHERE a.id = $id)-[k:knows]->{{1,{steps}}}(b:Person)"
    )
    for steps in (2, 3)
}
SHORTEST_PATH = (
    "FROM GRAPH_TABLE (people MATCH p = ANY SHORTEST "
    "(a:Person WHERE a.id = $source)-[k:knows]->+(b:Person WHERE b.id = $target) "
    "COLUMNS (path_length(p)))"
)
PERSON = ("id", "name", "age", "city")
KNOWS = ("id", "friend", "since")


# The questions about Pokec.
def graph(match: str, columns: str) -> str:
    return f"GRAPH_TABLE (people MATCH {match} COLUMNS ({columns}))"


ME = "(a:Person WHERE a.id = $id)"
DETAILS = "b.id, b.name, b.age, b.city"
# A pattern may use one relationship twice, which the question does not allow. These conditions
# are about the paths of three and four steps.
APART = {3: "k1.rowid <> k3.rowid", 4: "k1.rowid <> k3.rowid AND k2.rowid <> k4.rowid"}
# The same for "pattern", whose fourth relationship points backwards.
FOUR = f"{APART[3]} AND " + " AND ".join(f"k4.rowid <> k{step}.rowid" for step in (1, 2, 3))


def person(name: str, adults: bool) -> str:
    return f"({name}:Person WHERE {name}.age >= 18)" if adults else f"({name}:Person)"


def trail(steps: int, adults: bool = False) -> str:
    """A path of exactly this many steps from the person to b."""
    nodes = [*(person(f"m{i}", False) for i in range(1, steps)), person("b", adults)]
    return ME + "".join(f"-[k{i}:knows]->{node}" for i, node in enumerate(nodes, 1))


def exactly(steps: int, adults: bool) -> str:
    distinct = "DISTINCT " if steps > 1 else ""
    apart = f" WHERE {APART[steps]}" if steps in APART else ""
    return f"SELECT {distinct}id FROM " + graph(trail(steps, adults) + apart, "b.id")


def up_to(steps: int, adults: bool = False, details: bool = False) -> str:
    match = f"p = ANY SHORTEST {ME}-[k:knows]->{{1,{steps}}}{person('b', adults)}"
    return "SELECT DISTINCT * FROM " + graph(match, DETAILS if details else "b.id")


# DuckPGQ gives the rowids of the people on a path, and SQL turns them into their ids.
PATH = (
    "SELECT list(q.id ORDER BY step.n) FROM "
    + graph(
        "p = ANY SHORTEST (a:Person WHERE a.id = $source)-[k:knows]->{1,15}"
        "(b:Person WHERE b.id = $target)",
        "vertices(p) AS people",
    )
    + " AS found, unnest(found.people) WITH ORDINALITY AS step(number, n) "
    "JOIN Person q ON q.rowid = step.number"
)
# DuckPGQ cannot set a condition on the people along a path. This is DuckDB's own way to walk a
# graph, a recursive query that keeps one row for each person.
PATH_ADULTS = """
WITH RECURSIVE walk(id, path) USING KEY (id) AS (
    SELECT id, [id] FROM Person WHERE id = $source AND age >= 18
    UNION
    SELECT k.target, list_append(w.path, k.target)
    FROM walk w JOIN knows k ON k.source = w.id
    JOIN Person p ON p.id = k.target AND p.age >= 18
    WHERE len(w.path) <= 15
      AND NOT EXISTS (FROM recurring.walk r WHERE r.id IN (k.target, $target))
)
SELECT path FROM walk WHERE id = $target
"""
DIRECT = graph(
    "(a:Person WHERE a.id = $source)-[k:knows]->(b:Person WHERE b.id = $target)", "a.id, b.id"
)
VIA = graph(
    "(a:Person WHERE a.id = $source)-[k:knows]->(m:Person)-[j:knows]->"
    "(b:Person WHERE b.id = $target)",
    "a.id AS source, m.id AS middle, b.id AS target",
)
BOTH_ENDS = (
    "INSERT INTO {} SELECT a.id, b.id FROM Person a, Person b "
    "WHERE a.id = $source AND b.id = $target"
)
POKEC = {
    "person": "SELECT id, name, age, city FROM Person WHERE id = $id",
    "person_later": "SELECT * FROM (SELECT id, name, age, city FROM Person) WHERE id = $id",
    "any_friend": "FROM " + graph(f"{ME}-[k:knows]->(b:Person)", DETAILS) + " LIMIT 1",
    "ages": "SELECT age, count(*) FROM Person GROUP BY age",
    "ages_adults": "SELECT age, count(*) FROM Person WHERE age >= 18 GROUP BY age",
    "ages_distinct": "SELECT count(DISTINCT age) FROM Person",
    "count": "SELECT count(*), count(age) FROM Person",
    "age_range": "SELECT min(age), max(age), avg(age) FROM Person",
    **{f"exact_{steps}": exactly(steps, False) for steps in (1, 2, 3, 4)},
    **{f"exact_{steps}_adults": exactly(steps, True) for steps in (1, 2, 3, 4)},
    "up_to_2": up_to(2),
    "up_to_2_adults": up_to(2, adults=True),
    "up_to_2_details": up_to(2, details=True),
    "up_to_2_adults_details": up_to(2, adults=True, details=True),
    "up_to_3_adults_details": up_to(3, adults=True, details=True),
    "up_to_4_adults_details": up_to(4, adults=True, details=True),
    "mutual": "FROM "
    + graph(f"{ME}-[one:knows]->(m:Person)-[two:knows]->(a)", "one.since, m.id, two.since"),
    "pattern": "FROM "
    + graph(f"{trail(3)}<-[k4:knows]-(f:Person) WHERE {FOUR}", "f.id, f.name, f.age, f.city")
    + " LIMIT 1",
    "path": PATH,
    "path_adults": PATH_ADULTS,
    "all_paths": f"SELECT [id, id_1] FROM {DIRECT} UNION ALL "
    f"SELECT [source, middle, target] FROM {VIA} "
    "WHERE NOT EXISTS (FROM knows WHERE source = $source AND target = $target)",
    "add_person": "INSERT INTO Guest VALUES ($id) RETURNING id",
    "add_friend": BOTH_ENDS.format("VISITS") + " RETURNING source, 'VISITS', target",
    "add_friend_only": BOTH_ENDS.format("CALLS"),
    "change": "UPDATE Person SET extra = -1 WHERE id = $id",
}
PROOFS = {
    "add_person": "SELECT count(*), sum(id) FROM Guest",
    "add_friend": "SELECT count(*), sum(source), sum(target) FROM VISITS",
    "add_friend_only": "SELECT count(*), sum(source), sum(target) FROM CALLS",
    "change": "SELECT count(*), sum(id) FROM Person WHERE extra = -1",
}
NO_NODE = "Data is rows in tables, so there is no node without a label."
ONE_TABLE = "A row belongs to one table, and this needs a node with seven labels."
UNSUPPORTED = {
    "add_empty": NO_NODE,
    "add_pattern": NO_NODE,
    "add_big": ONE_TABLE,
    "add_100_big": ONE_TABLE,
    "change_any": "A query has to name the table that it changes.",
}


def use_graph_queries(connection: duckdb.DuckDBPyConnection) -> None:
    """Each connection has to switch the graph syntax on."""
    connection.execute("SET active_grammar_extensions = ['duckpgq']")


class Connection(Client):
    def __init__(self, database: duckdb.DuckDBPyConnection):
        self.connection = database.cursor()
        use_graph_queries(self.connection)

    def rows(self, query: str, parameters: dict | None = None) -> list[tuple]:
        return self.connection.execute(query, parameters).fetchall()

    def totals(self):
        [people] = self.rows("SELECT count(*), sum(age) FROM Person")
        [knows] = self.rows("SELECT count(*), sum(since) FROM knows")
        return [*people, *knows]

    def lookup(self, id):
        [row] = self.rows("SELECT name, age, city FROM Person WHERE id = $id", {"id": id})
        return row

    def within(self, id, steps):
        [(count, total)] = self.rows(STEPS[steps], {"id": id})
        return [count, total or 0]

    def by_city(self, low, high):
        query = (
            "SELECT city, count(*), sum(age) FROM Person WHERE age >= $low AND age < $high "
            "GROUP BY city ORDER BY city"
        )
        return self.rows(query, {"low": low, "high": high})

    def distance(self, source, target):
        found = self.rows(SHORTEST_PATH, {"source": source, "target": target})
        return found[0][0] if found else None

    def transaction(self, *statements: tuple[str, dict]) -> None:
        try:
            self.connection.execute("BEGIN")
            for statement, parameters in statements:
                self.connection.execute(statement, parameters)
            self.connection.execute("COMMIT")
        except duckdb.TransactionException as conflict:
            # DuckDB is optimistic: of two conflicting transactions, one fails and is run again.
            self.connection.execute("ROLLBACK")
            raise Retry from conflict

    def write_one(self, row):
        self.transaction(
            (
                "INSERT INTO Person VALUES ($id, $name, $age, $city)",
                {key: row[key] for key in PERSON},
            ),
            ("INSERT INTO knows VALUES ($id, $friend, $since)", {key: row[key] for key in KNOWS}),
        )

    def write_many(self, rows):
        batch = "FROM (SELECT unnest($rows) AS r)"
        self.transaction(
            (f"INSERT INTO Person SELECT r.id, r.name, r.age, r.city {batch}", {"rows": rows}),
            (f"INSERT INTO knows SELECT r.id, r.friend, r.since {batch}", {"rows": rows}),
        )

    def pokec(self, id, given):
        if id in UNSUPPORTED:
            raise Unsupported(UNSUPPORTED[id])
        rows = self.rows(POKEC[id], given or None)
        # An insert or update that returns nothing of its own gives the number of rows.
        return [] if id in ("add_friend_only", "change") else rows

    def pokec_proof(self, id):
        if id in UNSUPPORTED:
            raise Unsupported(UNSUPPORTED[id])
        return list(self.rows(PROOFS[id])[0])

    def close(self) -> None:
        self.connection.close()


class DuckPGQ(System):
    name = "DuckPGQ"
    version = "1.0.0"
    kind = "embedded"
    client = "Python library, duckdb 2.0.1"
    loader = "COPY FROM into tables with keys, then CREATE PROPERTY GRAPH"
    defaults = "Every commit reaches the disk before it is confirmed."
    sync = "default"
    synced = "This is the default (fsync_mode STANDARD): each commit syncs the write-ahead log."
    note = (
        "An extension of DuckDB. Traversals and shortest paths are graph queries; lookups, "
        "filters and writes are SQL on the same tables."
    )

    @contextmanager
    def running(self, folder, synced):
        build, checksum = BUILDS[platform.machine()]
        address = f"https://community-extensions.duckdb.org/v2.0.1/linux_{build}"
        packed = download(f"{address}/duckpgq.duckdb_extension.gz", checksum)
        extension = packed.with_suffix("")
        extension.write_bytes(gzip.decompress(packed.read_bytes()))
        self.folder = folder
        # DuckDB trusts a community extension's signature only if it installed the file itself.
        # This file is loaded by its path, and its checksum has just been compared.
        self.database = duckdb.connect(
            str(folder / "people.duckdb"), config={"allow_unsigned_extensions": True}
        )
        self.database.execute(f"LOAD '{extension}'")
        loaded = self.database.execute(
            "SELECT extension_version FROM duckdb_extensions() WHERE extension_name = 'duckpgq'"
        ).fetchall()
        assert loaded == [(COMMIT,)], loaded
        mode = self.database.execute("SELECT current_setting('fsync_mode')").fetchall()
        assert mode == [("STANDARD",)], mode
        use_graph_queries(self.database)
        yield
        self.database.close()

    def load(self, people, knows):
        for statement in (
            "CREATE TABLE Person(id BIGINT PRIMARY KEY, name VARCHAR, age BIGINT, city VARCHAR)",
            "CREATE TABLE knows(source BIGINT REFERENCES Person (id), "
            "target BIGINT REFERENCES Person (id), since BIGINT)",
            f"COPY Person FROM '{people}' (HEADER)",
            f"COPY knows FROM '{knows}' (HEADER)",
            "CREATE PROPERTY GRAPH people VERTEX TABLES (Person) EDGE TABLES (knows "
            "SOURCE KEY (source) REFERENCES Person (id) "
            "DESTINATION KEY (target) REFERENCES Person (id))",
        ):
            self.database.execute(statement)

    def prepare_writes(self):
        for statement in (
            "CREATE TABLE Guest(id BIGINT PRIMARY KEY)",
            "CREATE TABLE VISITS(source BIGINT REFERENCES Person (id), "
            "target BIGINT REFERENCES Person (id))",
            "CREATE TABLE CALLS(source BIGINT REFERENCES Person (id), "
            "target BIGINT REFERENCES Person (id))",
            "ALTER TABLE Person ADD COLUMN extra BIGINT",
        ):
            self.database.execute(statement)

    def connect(self):
        return Connection(self.database)

    def disk(self):
        self.database.execute("CHECKPOINT")
        return folder_size(self.folder)


SYSTEM = DuckPGQ
