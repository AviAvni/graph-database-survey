"""Questions about Pokec, a real social network, in the wording of this benchmark.

They are the questions of two older benchmarks: the one that ArangoDB published in 2015 and 2018
(https://github.com/weinberger/nosql-tests), and the larger one that Memgraph made from it. Nothing
here is copied from them. People and friendships have the labels and properties of our own graph,
so that every system loads both graphs in the same way. bench/pokec_data.py makes the files.

This module also asks the questions and checks the answers. It runs where the system runs, so it
uses nothing but Python itself."""

import hashlib
import json
import mmap
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .asking import Wrong, check, plain, timed
from .system import Client, System

ADULT = 18
PERSON = "n.id, n.name, n.age, n.city"
BIG = (
    "(:L1:L2:L3:L4:L5:L6:L7 {p1: true, p2: 42, p3: 'A text that is somewhat longer than the "
    "other one', p4: 'A short text', p5: 234.434, p6: 11.11, p7: false})"
)
ENDS = "MATCH (a:Person {id: $source}), (b:Person {id: $target}) "


@dataclass(frozen=True)
class Question:
    id: str
    group: str
    name: str
    text: str
    cypher: str
    times: int  # how many times it is asked in one pass, about other people where it can be
    proof: str = ""  # for writes: counts and sums that the writes change in a known way


def exact(steps: int, adults: bool) -> Question:
    """Only people at the end of a path of this length, on which no friendship appears twice."""
    between = "-[:KNOWS]->" + "()-[:KNOWS]->" * (steps - 1)
    only = f"WHERE n.age >= {ADULT} " if adults else ""
    plural = "s" if steps > 1 else ""
    return Question(
        id=f"exact_{steps}{'_adults' if adults else ''}",
        group="Exactly this many steps, adults only" if adults else "Exactly this many steps",
        name=f"{steps} step{plural}",
        text=f"Who is at the end of a path of exactly {steps} step{plural} from this person"
        f"{f', and at least {ADULT} years old' if adults else ''}?",
        cypher=f"MATCH (:Person {{id: $id}}){between}(n:Person) {only}RETURN "
        f"{'DISTINCT ' if steps > 1 else ''}n.id",
        times={1: 200, 2: 100, 3: 40, 4: 10}[steps],
    )


def up_to(steps: int, adults: bool, details: bool) -> Question:
    only = f"WHERE n.age >= {ADULT} " if adults else ""
    name = ", ".join(
        [f"{steps} steps"] + ["adults"] * adults + ["with details"] * details,
    )
    return Question(
        id=f"up_to_{steps}{'_adults' if adults else ''}{'_details' if details else ''}",
        group="Up to this many steps",
        name=name,
        text=f"Who can be reached in one to {steps} steps"
        f"{f' and is at least {ADULT} years old' if adults else ''}"
        f"{', with all their details' if details else ''}?",
        cypher=f"MATCH (:Person {{id: $id}})-[:KNOWS*1..{steps}]->(n:Person) {only}"
        f"RETURN DISTINCT {PERSON if details else 'n.id'}",
        times={2: 100, 3: 20, 4: 5}[steps],
    )


READ = [
    Question("person", "Finding people", "One person", "What is known about this person?",
             f"MATCH (n:Person {{id: $id}}) RETURN {PERSON}", 500),
    Question("person_later", "Finding people", "One person, asked indirectly",
             "The same, but the query names the id only after it has named all people.",
             f"MATCH (n:Person) WITH n WHERE n.id = $id RETURN {PERSON}", 500),
    Question("any_friend", "Finding people", "Any one friend",
             "Who is a friend of this person? One friend is enough, whoever it is.",
             f"MATCH (:Person {{id: $id}})-[:KNOWS]->(n) RETURN {PERSON} LIMIT 1", 500),
    Question("ages", "Summing up everyone", "People of each age", "How many people have each age?",
             "MATCH (n:Person) RETURN n.age, count(*)", 5),
    Question("ages_adults", "Summing up everyone", "Adults of each age",
             f"The same for people who are at least {ADULT}.",
             f"MATCH (n:Person) WHERE n.age >= {ADULT} RETURN n.age, count(*)", 5),
    Question("ages_distinct", "Summing up everyone", "Different ages",
             "How many different ages are there?",
             "MATCH (n:Person) RETURN count(DISTINCT n.age)", 5),
    Question("count", "Summing up everyone", "Count",
             "How many people are there, and how many of them have an age?",
             "MATCH (n) RETURN count(n), count(n.age)", 5),
    Question("age_range", "Summing up everyone", "Lowest, highest, average",
             "What are the lowest, the highest and the average age?",
             "MATCH (n) RETURN min(n.age), max(n.age), avg(n.age)", 5),
    *(exact(steps, adults) for adults in (False, True) for steps in (1, 2, 3, 4)),
    *(up_to(2, adults, details) for details in (False, True) for adults in (False, True)),
    up_to(3, True, True),
    up_to(4, True, True),
    Question("mutual", "Patterns and paths", "Friends back",
             "Which friends of this person call them a friend too, and since when do both?",
             "MATCH (n:Person {id: $id})-[one:KNOWS]->(m)-[two:KNOWS]->(n) "
             "RETURN one.since, m.id, two.since", 200),
    Question("pattern", "Patterns and paths", "Long pattern",
             "Who is a friend of somebody at the end of a path of three steps? One person is "
             "enough, and no friendship may appear twice.",
             "MATCH (:Person {id: $id})-[:KNOWS]->()-[:KNOWS]->()-[:KNOWS]->()<-[:KNOWS]-(n) "
             f"RETURN {PERSON} LIMIT 1", 100),
    Question("path", "Patterns and paths", "Shortest path",
             "What is a shortest path from one person to another, with at most 15 steps?",
             f"{ENDS}MATCH p = shortestPath((a)-[:KNOWS*..15]->(b)) "
             "RETURN [n IN nodes(p) | n.id]", 50),
    Question("path_adults", "Patterns and paths", "Shortest path, adults",
             f"The same, if everybody on the path has to be at least {ADULT}.",
             f"{ENDS}MATCH p = shortestPath((a)-[:KNOWS*..15]->(b)) "
             f"WHERE all(n IN nodes(p) WHERE n.age >= {ADULT}) RETURN [n IN nodes(p) | n.id]", 50),
    Question("all_paths", "Patterns and paths", "All shortest paths",
             "Which are all the shortest paths from one person to another, with at most 2 steps?",
             f"{ENDS}MATCH p = allShortestPaths((a)-[:KNOWS*..2]->(b)) "
             "RETURN [n IN nodes(p) | n.id]", 50),
]  # fmt: skip
WRITE = [
    Question("add_person", "Adding", "Person", "Add a person with an id, and give it back.",
             "CREATE (n:Guest {id: $id}) RETURN n.id", 200,
             "MATCH (n:Guest) RETURN count(n), sum(n.id)"),
    Question("add_empty", "Adding", "Empty node", "Add a node without a label or a property.",
             "CREATE ()", 200, "MATCH (n) RETURN count(n)"),
    Question("add_big", "Adding", "Big node", "Add a node with seven labels and seven properties.",
             f"CREATE {BIG}", 200, "MATCH (n:L1:L7) RETURN count(n), sum(n.p2)"),
    Question("add_100_big", "Adding", "100 big nodes", "Add 100 such nodes with one request.",
             f"UNWIND range(1, 100) AS x CREATE {BIG}", 50,
             "MATCH (n:L1:L7) RETURN count(n), sum(n.p2)"),
    Question("add_friend", "Adding", "Friendship, returned",
             "Connect two people, and give the new relationship back.",
             f"{ENDS}CREATE (a)-[e:VISITS]->(b) RETURN a.id, type(e), b.id", 200,
             "MATCH (a:Person)-[e:VISITS]->(b:Person) RETURN count(e), sum(a.id), sum(b.id)"),
    Question("add_friend_only", "Adding", "Friendship",
             "Connect two people, and give nothing back.",
             f"{ENDS}CREATE (a)-[:CALLS]->(b)", 200,
             "MATCH (a:Person)-[e:CALLS]->(b:Person) RETURN count(e), sum(a.id), sum(b.id)"),
    Question("add_pattern", "Adding", "Two nodes, connected",
             "Add two empty nodes and a relationship between them.",
             "CREATE ()-[:MEETS]->()", 200, "MATCH ()-[e:MEETS]->() RETURN count(e)"),
    Question("change", "Changing", "One person", "Give this person one more property.",
             "MATCH (n:Person {id: $id}) SET n.extra = -1", 200,
             "MATCH (n:Person) WHERE n.extra = -1 RETURN count(n), sum(n.id)"),
    Question("change_any", "Changing", "One node, label not named",
             "The same, but the query does not say that the id is a person’s.",
             "MATCH (n {id: $id}) SET n.extra = -1", 50,
             "MATCH (n:Person) WHERE n.extra = -1 RETURN count(n), sum(n.id)"),
]  # fmt: skip
QUESTIONS = {question.id: question for question in [*READ, *WRITE]}
CYPHER = {question.id: question.cypher for question in QUESTIONS.values()}
PROOFS = {question.id: question.proof for question in WRITE}
# The names of the workloads, which have to differ from those of the other parts.
READS = [f"pokec_{question.id}" for question in READ]
WRITES = [f"pokec_{question.id}" for question in WRITE]

WARM_UP, PASSES = 10, 3  # seconds of untimed questions, and how many passes are timed after them
ONCE, TOO_LONG = 120, 600  # seconds for one pass. It is not repeated, or it is stopped.


class TooSlow(Exception):
    pass


# "all_paths" for a system that has no search for all shortest paths. With at most two steps it is
# no work to take every path and keep the shortest.
ALL_PATHS = (
    "MATCH p = (a:Person {id: $source})-[:KNOWS*1..2]->(b:Person {id: $target}) "
    "WITH collect(p) AS paths, min(length(p)) AS least UNWIND paths AS path "
    "WITH path, least WHERE length(path) = least RETURN [n IN nodes(path) | n.id]"
)


def named(id: str) -> str:
    """The question with a name for every relationship on the path."""
    query = CYPHER[id]
    for hop in range(query.count("[:KNOWS]")):
        query = query.replace("[:KNOWS]", f"[r{hop}:KNOWS]", 1)
    return query


def each_once(id: str) -> str:
    """For a system that may follow one relationship twice on a path. Cypher does not allow that, so
    the query compares them. Two neighbours on a path are the same only if somebody is their own
    friend, and nobody is."""
    query, hops = named(id), CYPHER[id].count("[:KNOWS]")
    different = " AND ".join(
        f"id(r{one}) <> id(r{other})"
        for one in range(hops)
        for other in range(one + 1, hops)
        # The last hop of the long pattern goes the other way, and can be the one before it.
        if other - one > 1 or (id == "pattern" and other == hops - 1)
    )
    if " WHERE " in query:
        return query.replace(" WHERE ", f" WHERE {different} AND ")
    return query.replace(" RETURN ", f" WHERE {different} RETURN ")


# The questions in which one relationship could be on a path twice.
LONG = ["exact_3", "exact_4", "exact_3_adults", "exact_4_adults", "pattern"]


def digest(rows: list) -> list:
    """Stands for rows in any order, which can be many: their number, and a checksum."""
    lines = sorted(json.dumps(row, separators=(",", ":")) for row in rows)
    return [len(lines), hashlib.sha256("\n".join(lines).encode()).hexdigest()[:16]]


class Links:
    """Who is whose friend, from a file that several processes can share."""

    def __init__(self, path: Path):
        with path.open("rb") as file:
            whole = memoryview(mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ)).cast("i")
        people = whole[0]
        self.start, rest = whole[1 : people + 2], whole[people + 2 :]
        self.age, self.targets = rest[:people], rest[people:]
        self.people = people
        self.valid: set[tuple[int, int]] = set()

    def friends(self, id: int) -> memoryview:
        return self.targets[self.start[id - 1] : self.start[id]]

    def ends(self, id: int, wanted: int | None = None):
        """Everybody who can be the answer to "pattern", or only this one, maybe several times."""
        if wanted is not None:
            befriended = set(self.friends(wanted))
        for second in self.friends(id):
            for third in self.friends(second):
                for fourth in self.friends(third):
                    used = {(id, second), (second, third), (third, fourth)}
                    if len(used) < 3:
                        continue
                    if wanted is not None:
                        if fourth in befriended and (wanted, fourth) not in used:
                            yield wanted
                    else:
                        yield used, fourth

    def fits_pattern(self, id: int, answer: int) -> bool:
        if (id, answer) not in self.valid and next(self.ends(id, answer), None):
            self.valid.add((id, answer))
        return (id, answer) in self.valid


class Asking:
    """Asks the questions of one workload after another, and checks every answer."""

    def __init__(self, data: Path, system: System, alive: Callable):
        self.cases = json.loads((data / "pokec.json").read_text())
        self.links = Links(data / "links.bin")
        self.system, self.alive = system, alive
        self.ready, self.ready_to_write = False, False

    def check_answer(self, id: str, given: dict, expected, rows: list) -> None:
        rows = plain(rows)
        if id in ("any_friend", "pattern"):
            self.check_any(id, given, expected, rows)
        elif id in ("path", "path_adults"):
            self.check_path(id, given, expected, rows)
        elif id == "age_range":
            [[low, high, average]] = rows
            check(given, expected, [low, high, round(average, 6)])
        else:
            check(given, expected, digest(rows))

    def check_any(self, id: str, given: dict, possible: bool, rows: list) -> None:
        check(given, int(possible), len(rows))
        if not rows:
            return
        [[answer, name, age, city]] = rows
        right = [f"Person {answer}", self.links.age[answer - 1]] == [name, age] and city
        if id == "any_friend":
            right = right and answer in self.links.friends(given["id"])
        else:
            right = right and self.links.fits_pattern(given["id"], answer)
        if not right:
            raise Wrong(f"{id} for {given}: {rows[0]} is not a possible answer")

    def check_path(self, id: str, given: dict, steps: int | None, rows: list) -> None:
        """Any shortest path is right, so this looks at every step."""
        if steps is None or not rows:
            check(given, steps, None if not rows or rows == [[None]] else rows)
            return
        [[path]] = rows
        check(given, [given["source"], steps, given["target"]], [path[0], len(path) - 1, path[-1]])
        for one, next_one in zip(path, path[1:], strict=False):
            if next_one not in self.links.friends(one):
                raise Wrong(f"{id} for {given}: {one} and {next_one} are not friends, in {path}")
        if id == "path_adults" and any(self.links.age[one - 1] < ADULT for one in path):
            raise Wrong(f"{id} for {given}: not everybody in {path} is an adult")

    def one_pass(self, client: Client, id: str) -> list[float]:
        times, started = [], time.monotonic()
        for given, expected in self.cases[id]:
            rows, took = timed(client.pokec, id, given)
            times.append(took)
            self.alive()
            self.check_answer(id, given, expected, rows)
            if time.monotonic() - started > TOO_LONG:
                count = f"{len(times)} of {len(self.cases[id])} questions"
                raise TooSlow(f"{count} took more than {TOO_LONG // 60} minutes")
        return times

    def read(self, client: Client, id: str) -> dict:
        started = time.monotonic()
        first = self.one_pass(client, id)
        if time.monotonic() - started > ONCE:
            return {"first": first, "later": [first]}
        started = time.monotonic()
        while time.monotonic() - started < WARM_UP:
            self.one_pass(client, id)
        return {"first": first, "later": [self.one_pass(client, id) for _ in range(PASSES)]}

    def write(self, client: Client, id: str) -> dict:
        """Every write is done once. What they have changed is counted before and afterwards."""
        cases, times = self.cases[id], []
        before = plain(client.pokec_proof(id))
        for given in cases["given"]:
            rows, took = timed(client.pokec, id, given)
            times.append(took)
            self.alive()
            if id == "add_person":
                check(given, [[given["id"]]], rows)
            elif id == "add_friend":
                check(given, [given["source"], given["target"]], [rows[0][0], rows[0][-1]])
        after = plain(client.pokec_proof(id))
        check(id, cases["changed"], [new - (old or 0) for new, old in zip(after, before)])  # noqa: B905
        return {"first": times}

    def run(self, workload: str) -> dict:
        id = workload.removeprefix("pokec_")
        if not self.ready:
            self.system.allow_long_answers()
            self.ready = True
        if workload in WRITES and not self.ready_to_write:
            self.system.prepare_writes()
            self.ready_to_write = True
        client = self.system.connect()
        found = self.write(client, id) if workload in WRITES else self.read(client, id)
        client.close()
        return found
