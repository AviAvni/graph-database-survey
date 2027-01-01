# /// script
# requires-python = ">=3.12"
# dependencies = ["pycozo[embedded]==0.7.6"]
# ///
"""CozoDB, as a library inside the program, on its RocksDB storage engine."""

from contextlib import contextmanager

from pycozo.client import Client as Database

from bench.system import Client, System, Unsupported, folder_size, rows_of, split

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

# The questions about Pokec. A stored relation is read by its key where the key is bound.
PERSON = "*person{id, name, age, city}"
ADULT = "*person{id: LAST, age}, age >= 18"
DETAILS = "?[id, name, age, city]"


def hops(*people: str) -> str:
    return ", ".join(
        f"*knows{{source: {source}, target: {target}}}"
        for source, target in zip(people, people[1:], strict=False)
    )


# A rule body joins relations and may use one relationship in two places, which the question does
# not allow. These conditions are about the paths of three and four steps.
EXACT = {
    1: hops("$id", "b"),
    2: hops("$id", "b", "c"),
    3: hops("$id", "b", "c", "d") + ", or(c != $id, d != b)",
    4: hops("$id", "b", "c", "d", "e")
    + ", or(c != $id, d != b), or(b != d, c != e), or(d != $id, e != b)",
}


def exactly(steps: int, adults: bool) -> str:
    last = "bcde"[steps - 1]
    only = ", " + ADULT.replace("LAST", last) if adults else ""
    return f"?[{last}] := {EXACT[steps]}{only}"


def reached(steps: int, adults: bool = False, details: bool = False) -> str:
    """The rules of traversal(), which here keep the person if a path returns to them."""
    rules = ["r1[b] := *knows{source: $id, target: b}"]
    rules += [FOLLOW.format(step=step, previous=step - 1) for step in range(2, steps + 1)]
    head = DETAILS if details else "?[id]"
    body = f"r{steps}[id]"
    if details:
        body += f", {PERSON}" + (", age >= 18" if adults else "")
    elif adults:
        body += ", *person{id, age}, age >= 18"
    return "\n".join([*rules, f"{head} := {body}"])


BFS = """
p[x, y, path] <~ ShortestPathBFS({edges}, s[], g[])
?[path] := p[x, y, path], !is_null(path), length(path) <= 16
"""
POKEC = {
    "person": f"{DETAILS} := id = $id, {PERSON}",
    "person_later": f"{DETAILS} := {PERSON}, id == $id",
    "any_friend": f"{DETAILS} := *knows{{source: $id, target: id}}, {PERSON}\n:limit 1",
    "ages": "?[age, count(id)] := *person{id, age}",
    "ages_adults": "?[age, count(id)] := *person{id, age}, age >= 18",
    "ages_distinct": "?[count_unique(age)] := *person{id, age}",
    "count": "?[count(id), count(age)] := *person{id, age}",
    "age_range": "?[min(age), max(age), mean(age)] := *person{id, age}",
    **{f"exact_{steps}": exactly(steps, False) for steps in EXACT},
    **{f"exact_{steps}_adults": exactly(steps, True) for steps in EXACT},
    "up_to_2": reached(2),
    "up_to_2_adults": reached(2, adults=True),
    "up_to_2_details": reached(2, details=True),
    "up_to_2_adults_details": reached(2, adults=True, details=True),
    "up_to_3_adults_details": reached(3, adults=True, details=True),
    "up_to_4_adults_details": reached(4, adults=True, details=True),
    "mutual": "?[out, m, back] := *knows{source: $id, target: m, since: out}, "
    "*knows{source: m, target: $id, since: back}",
    # The fourth relationship runs from the person who is asked for to d.
    "pattern": f"{DETAILS} := {EXACT[3]}, {hops('id', 'd')}, id != c, "
    f"or(id != b, d != c), or(id != $id, d != b), {PERSON}\n:limit 1",
    "path": "s[] <- [[$source]]\ng[] <- [[$target]]" + BFS.format(edges="*knows[]"),
    # The search takes a relation of relationships, so one with only the adults is made for it.
    "path_adults": "adult[id] := *person{id, age}, age >= 18\n"
    "friends[a, b] := *knows{source: a, target: b}, adult[a], adult[b]\n"
    "s[x] := x = $source, adult[x]\ng[x] := x = $target, adult[x]" + BFS.format(edges="friends[]"),
    "all_paths": """
direct[x] := *knows{source: $source, target: $target}, x = 1
one[path] := direct[_], path = [$source, $target]
two[path] := *knows{source: $source, target: m}, *knows{source: m, target: $target},
    path = [$source, m, $target]
?[path] := one[path]
?[path] := two[path], not direct[1]
""",
    # A pair of braces is a query, and the script is one transaction that answers with the last.
    "add_person": "{?[id] <- [[$id]] :put guest {id}}\n{?[id] := id = $id, *guest{id}}",
    "add_friend": """
{?[source, target] := source = $source, target = $target, *person{id: source},
    *person{id: target}
 :put visits {source, target}}
{?[source, kind, target] := source = $source, target = $target, kind = "visits",
    *visits{source, target}}
""",
    "add_friend_only": """
?[source, target] := source = $source, target = $target, *person{id: source}, *person{id: target}
:put calls {source, target}
""",
    "change": "?[id, extra] := id = $id, *person{id}, extra = -1\n:update person {id => extra}",
}
PROOFS = {
    "add_person": "?[count(id), sum(id)] := *guest{id}",
    "add_friend": "?[count(source), sum(source), sum(target)] := *visits{source, target}",
    "add_friend_only": "?[count(source), sum(source), sum(target)] := *calls{source, target}",
    "change": "?[count(id), sum(id)] := *person{id, extra}, extra == -1",
    "change_any": "?[count(id), sum(id)] := *person{id, extra}, extra == -1",
}
NO_NODE = "Data is rows in named relations with keys, so there is no node without one."
ONE_RELATION = "A row belongs to one relation, and this needs a node with seven labels."
UNSUPPORTED = {
    "add_empty": NO_NODE,
    "add_pattern": NO_NODE,
    "add_big": ONE_RELATION,
    "add_100_big": ONE_RELATION,
    "change_any": "A query has to name the relation that it reads.",
}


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

    def pokec(self, id, given):
        if id in UNSUPPORTED:
            raise Unsupported(UNSUPPORTED[id])
        return self.rows(POKEC[id], **given)

    def pokec_proof(self, id):
        if id in UNSUPPORTED:
            raise Unsupported(UNSUPPORTED[id])
        return self.rows(PROOFS[id])[0]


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

    def prepare_writes(self):
        main = self.connect()
        main.rows(":create guest {id: Int}")
        main.rows(":create visits {source: Int, target: Int}")
        main.rows(":create calls {source: Int, target: Int}")
        # A relation has fixed columns, so the one for the new property is added here.
        main.rows(
            "?[id, name, age, city, extra] := *person{id, name, age, city}, extra = null\n"
            ":replace person {id => name, age, city, extra: Int? default null}"
        )

    def connect(self):
        return Connection(self.database)

    def disk(self):
        self.database.run("::compact")
        return folder_size(self.folder)


SYSTEM = CozoDB
