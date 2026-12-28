"""Defines what is asked. The Cypher text is the reference wording. A system with another language
gets a query with the same meaning, and the same answers are expected."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Workload:
    id: str
    name: str
    question: str
    cypher: str


CREATE = (
    "MATCH (friend:Person {id: row.friend}) "
    "CREATE (:Person {id: row.id, name: row.name, age: row.age, city: row.city})"
    "-[:KNOWS {since: row.since}]->(friend)"
)


def within(steps: int) -> Workload:
    pattern = "[:KNOWS]" if steps == 1 else f"[:KNOWS*1..{steps}]"
    return Workload(
        id=f"steps_{steps}",
        name=f"Traversal, {steps} step{'s' if steps > 1 else ''}",
        question=f"How many other people can this person reach in at most {steps} step"
        f"{'s' if steps > 1 else ''}, and what is the sum of their ids?",
        cypher=f"MATCH (a:Person {{id: $id}})-{pattern}->(b:Person) WHERE b.id <> $id "
        "WITH DISTINCT b RETURN count(b), sum(b.id)",
    )


WORKLOADS = [
    Workload(
        id="load",
        name="Bulk load",
        question="Load both files, with an index on Person.id. How many people and relationships "
        "are there, and what are the sums of their ages and years?",
        cypher="MATCH (p:Person) RETURN count(p), sum(p.age); "
        "MATCH (:Person)-[k:KNOWS]->(:Person) RETURN count(k), sum(k.since)",
    ),
    Workload(
        id="lookup",
        name="Lookup",
        question="What are the name, age and city of the person with this id?",
        cypher="MATCH (p:Person {id: $id}) RETURN p.name, p.age, p.city",
    ),
    within(1),
    within(2),
    within(3),
    Workload(
        id="aggregate",
        name="Filter and aggregate",
        question="For people in this age range: how many live in each city, and what is the sum "
        "of their ages?",
        cypher="MATCH (p:Person) WHERE p.age >= $low AND p.age < $high "
        "RETURN p.city AS city, count(p), sum(p.age) ORDER BY city",
    ),
    Workload(
        id="shortest_path",
        name="Shortest path",
        question="What is the smallest number of steps from one person to another, following "
        "relationships in their direction? Null if there is no path.",
        cypher="MATCH (a:Person {id: $source}), (b:Person {id: $target}) "
        "MATCH p = shortestPath((a)-[:KNOWS*]->(b)) RETURN length(p)",
    ),
    Workload(
        id="write_single",
        name="Single writes",
        question="Add one person who knows one existing person, in a transaction of its own.",
        cypher=f"WITH $row AS row {CREATE}",
    ),
    Workload(
        id="write_batch",
        name="Batched writes",
        question="Add 1,000 people who each know one existing person, in one transaction.",
        cypher=f"UNWIND $rows AS row {CREATE}",
    ),
    Workload(
        id="mixed",
        name="Mixed reads and writes",
        question="Eight clients at once. Of their requests, 40% are lookups, 40% are one-step "
        "traversals and 20% are single writes.",
        cypher="As in lookup, steps_1 and write_single",
    ),
]

READS = ["lookup", "steps_1", "steps_2", "steps_3", "aggregate", "shortest_path"]
WRITES = ["write_single", "mixed", "write_batch"]  # in the order in which they run
