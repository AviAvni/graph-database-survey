# /// script
# requires-python = ">=3.12"
# dependencies = ["pycozo[embedded]==0.7.6"]
# ///
"""CozoDB, as a library inside the program, on its RocksDB storage engine."""

from contextlib import contextmanager

from pycozo.client import Client as Database

from bench.system import Client, System, folder_size, rows_of, split

# CozoDB's language is CozoScript, a form of Datalog. A relation is a set, so every person that a
# rule reaches is counted once.
FOLLOW = (
    "r{step}[b] := r{previous}[b]\nr{step}[b] := r{previous}[a], *knows{{source: a, target: b}}"
)


def traversal(steps: int) -> str:
    rules = ["r1[b] := *knows{source: $id, target: b}"]
    rules += [FOLLOW.format(step=step, previous=step - 1) for step in range(2, steps + 1)]
    return "\n".join([*rules, f"?[count(b), sum(b)] := r{steps}[b], b != $id"])


STEPS = {steps: traversal(steps) for steps in (1, 2, 3)}
# Its own breadth-first search. It gives a null path if there is none.
SHORTEST_PATH = """
s[] <- [[$source]]
g[] <- [[$target]]
p[x, y, path] <~ ShortestPathBFS(*knows[], s[], g[])
?[steps] := p[x, y, path], !is_null(path), steps = length(path) - 1
"""
# Each pair of braces is a query, and the script is one transaction. As in the reference, the
# person is only added if the friend exists.
WRITE = """
{new[id, name, age, city, friend] <- $rows
 ?[id, name, age, city] := new[id, name, age, city, friend], *person{id: friend}
 :put person {id => name, age, city}}
{new[source, target, since] <- $knows
 ?[source, target, since] := new[source, target, since], *person{id: target}
 :put knows {source, target => since}}
"""
# The index gives the k nearest, and ef is how many candidates it looks at.
NEAR = "~person_vector:near{id | query: vec($vector), k: 10, ef: $ef, bind_distance: d}"
NEAREST = f"?[d, id] := {NEAR} :order d"
NEAREST_KNOWN = f"""
near[id] := {NEAR}
known[b] := near[a], *knows{{source: a, target: b}}
ids[collect(id)] := near[id]
sums[count(b), sum(b)] := known[b]
?[ids, n, total] := ids[ids], sums[n, total]
"""
KNOWN_NEAREST = """
reached[b] := *knows{source: $id, target: b}
reached[b] := *knows{source: $id, target: a}, *knows{source: a, target: b}
?[d, b] := reached[b], b != $id, *person_vector{id: b, v}, d = cos_dist(v, vec($vector))
:order d
:limit 10
"""
CSV = "<~ CsvReader(url: 'file://{}', types: [{}], has_headers: true)"


class Connection(Client):
    def __init__(self, database: Database):
        self.database = database

    def rows(self, script: str, **parameters) -> list[list]:
        return self.database.run(script, parameters)["rows"]

    def totals(self):
        [people] = self.rows("?[count(id), sum(age)] := *person{id, age}")
        [knows] = self.rows("?[count(a), sum(since)] := *knows{source: a, target: b, since}")
        return [*people, *knows]

    def lookup(self, id):
        [row] = self.rows("?[name, age, city] := *person{id: $id, name, age, city}", id=id)
        return row

    def within(self, id, steps):
        [row] = self.rows(STEPS[steps], id=id)
        return row

    def by_city(self, low, high):
        query = (
            "?[city, count(id), sum(age)] := *person{id, age, city}, age >= $low, age < $high "
            ":order city"
        )
        return self.rows(query, low=low, high=high)

    def distance(self, source, target):
        found = self.rows(SHORTEST_PATH, source=source, target=target)
        return found[0][0] if found else None

    def write_many(self, rows):
        self.rows(
            WRITE,
            rows=[[r["id"], r["name"], r["age"], r["city"], r["friend"]] for r in rows],
            knows=[[r["id"], r["friend"], r["since"]] for r in rows],
        )

    def write_one(self, row):
        self.write_many([row])

    def nearest(self, vector, width):
        return [id for _, id in self.rows(NEAREST, vector=vector, ef=width)]

    def nearest_known(self, vector, width):
        [row] = self.rows(NEAREST_KNOWN, vector=vector, ef=width)
        return row

    def known_nearest(self, id, vector):
        return [other for _, other in self.rows(KNOWN_NEAREST, id=id, vector=vector)]


class CozoDB(System):
    name = "CozoDB"
    version = "0.7.6"
    kind = "embedded"
    client = "Python library, pycozo 0.7.6"
    loader = "its CsvReader, into relations keyed by the ids"
    defaults = (
        "A confirmed commit survives a crash of the program, but not a power loss, because it is "
        "not synced to disk."
    )
    sync = "none"
    synced = "CozoDB has no setting that makes its RocksDB storage engine sync every commit."
    # CozoDB has no defaults for these three: every index and every search has to give them. The
    # documentation's example has an ef_construction of 20, with which the index misses many people.
    width = 20
    vectors = (
        "HNSW with m 16 and ef_construction 100, the lowest defaults of the other systems, as "
        "CozoDB has none, and the ef 20 of the documentation's example"
    )
    note = (
        "Queries are CozoScript, a form of Datalog. It runs on the RocksDB engine; CozoDB's "
        "SQLite engine syncs its commits but is a different storage engine."
    )

    def convert(self, people, knows, folder):
        """Each file is one transaction, and a transaction has to fit in memory."""
        return people, split(knows, folder)

    @contextmanager
    def running(self, folder, synced):
        self.folder = folder
        # One object for all threads. It is the database, and it has no separate connections.
        self.database = Database("rocksdb", str(folder / "people"), dataframe=False)
        yield
        self.database.close()

    def load(self, people, knows):
        main = self.connect()
        main.rows(":create person {id: Int => name: String, age: Int, city: String}")
        main.rows(":create knows {source: Int, target: Int => since: Int}")
        main.rows(
            "?[id, name, age, city] "
            + CSV.format(people, "'Int', 'String', 'Int', 'String'")
            + " :put person {id => name, age, city}"
        )
        for part in sorted(knows.glob("knows-*.csv")):
            main.rows(
                "?[source, target, since] "
                + CSV.format(part, "'Int', 'Int', 'Int'")
                + " :put knows {source, target => since}"
            )

    def add_vectors(self, vectors):
        main = self.connect()
        main.rows(":create person_vector {id: Int => v: <F32; 128>}")
        for rows in rows_of(vectors, 1000):
            main.rows(
                "?[id, v] <- $rows :put person_vector {id => v}",
                rows=[[row["id"], row["vector"]] for row in rows],
            )
        # This builds the index over all rows before it returns.
        main.rows(
            "::hnsw create person_vector:near "
            "{dim: 128, dtype: F32, fields: [v], distance: Cosine, m: 16, ef_construction: 100}"
        )

    def connect(self):
        return Connection(self.database)

    def disk(self):
        self.database.run("::compact")
        return folder_size(self.folder)


SYSTEM = CozoDB
