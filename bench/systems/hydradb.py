# /// script
# requires-python = ">=3.12"
# dependencies = ["neo4j==6.4.1"]
# ///
"""HydraDB, one node that keeps its object store in a local directory."""

import csv
import re
from contextlib import contextmanager
from itertools import count, islice

from neo4j import GraphDatabase
from neo4j.exceptions import TransientError

from bench.pokec import CYPHER as CYPHER_OF
from bench.pokec import PROOFS
from bench.system import (
    COUNT_KNOWS,
    COUNT_PEOPLE,
    CYPHER,
    WHOLE,
    CypherClient,
    Retry,
    System,
    Unsupported,
    container,
    in_parts,
    port_of,
    size_inside,
)
from probes.common import wait_until

TOKEN = "local-development-token-32-bytes"
IMAGE = (
    "ghcr.io/hydra-db/hydradb:0.6.0"
    "@sha256:dad3ed19f3dd4ceb8d2e304a6e2bcc23259faef107aabbfd04c0d93b9caf5ae7"
)
SETTINGS = {
    "CLOUD_PROVIDER": "local",
    "LOCAL_PATH": "/tmp",
    "GRAPH_AUTH_TOKEN_FILE": "/run/secrets/auth-token",
    "GRAPH_ALLOW_PLAINTEXT": "true",
    "GRAPH_USAGE_REPORT_ENABLED": "false",
    # It stops a query after 30 seconds by default. Only our limit should count.
    "GRAPH_MAX_QUERY_RUNTIME_MS": "1200000",
}
PEOPLE = (
    "UNWIND $rows AS row MERGE (n {id: row.id}) "
    "SET n:Person, n.name = row.name, n.age = row.age, n.city = row.city, n.number = row.id"
)
# The batch form wants every relationship to have an id of its own.
KNOWS = (
    "UNWIND $rows AS row MATCH (a:Person {id: row.source}), (b:Person {id: row.target}) "
    "CREATE (a)-[:KNOWS {id: row.id, since: row.since}]->(b)"
)
BATCH = 1000  # one request may hold 1,024


def batches(rows):
    rows = iter(rows)
    while batch := list(islice(rows, BATCH)):
        yield batch


COUNT_KNOWS_OF = (
    "MATCH (a:Person) WHERE a.id >= $low AND a.id < $high "
    "MATCH (a)-[k:KNOWS]->(:Person) RETURN count(k), sum(k.since)"
)


def steps(most: int) -> str:
    """The same question, adding up a copy of the id: sum() refuses the id itself."""
    return CYPHER[f"steps_{most}"].replace("sum(b.id)", "sum(b.number)")


NO_RETURN = Unsupported("A statement that creates something cannot also return it here.")
NO_EMPTY = Unsupported("Every node needs an id here, and this needs a node without properties.")


class Session(CypherClient):
    TEXT = CYPHER | {
        "steps_1": steps(1),
        "steps_2": steps(2),
        "steps_3": steps(3),
        # shortestPath cannot give a length, so this is the path procedure.
        "shortest_path": "CALL algo.SPpaths({sourceNode: $source, targetNode: $target, "
        "relTypes: ['KNOWS'], relDirection: 'outgoing', maxLen: $most, pathCount: 1}) "
        "YIELD pathWeight RETURN pathWeight",
    }

    SP_PATHS = (
        "CALL algo.SPpaths({{sourceNode: $source, targetNode: $target, relTypes: ['KNOWS'], "
        "relDirection: 'outgoing', maxLen: {}, pathCount: {}}}) YIELD path RETURN path"
    )
    POKEC = {
        "path_adults": Unsupported(
            "Its shortest path search has no condition on the people along the way."
        ),
        "all_paths": SP_PATHS.format(2, 0),
        "add_person": NO_RETURN,
        "add_empty": NO_EMPTY,
        "add_big": CYPHER_OF["add_big"].replace("(:L1", "(n:L1").replace("{p1", "{id: $id, p1"),
        "add_100_big": Unsupported("A batch can give each new node only one label here."),
        "add_friend": NO_RETURN,
        # CREATE finds the nodes at both ends by their ids.
        "add_friend_only": "CREATE ({id: $source})-[:CALLS]->({id: $target})",
        "add_pattern": NO_EMPTY,
    }
    POKEC_PROOFS = {
        id: re.sub(r"sum\((\w)\.id\)", r"sum(\1.number)", query) for id, query in PROOFS.items()
    }

    new_ids = count(20_000_000)  # beyond the largest network

    def __init__(self, driver):
        self.session = driver.session()

    def rows(self, query: str, **parameters) -> list[list]:
        return [record.values() for record in self.session.run(query, parameters)]

    def totals(self) -> list[int]:
        [people] = self.rows(COUNT_PEOPLE)
        if people[0] < WHOLE:
            [knows] = self.rows(COUNT_KNOWS)
        else:  # a query may read 250,000 relationships, and this one needs more
            knows = in_parts(
                people[0],
                lambda low, high: self.rows(COUNT_KNOWS_OF, low=low, high=high)[0],
                size=2_500,
            )
        return [*people, *knows]

    def pokec(self, id, given):
        if id in ("path", "all_paths"):
            # As in distance(), but no path may have more than 15 steps.
            tries = [self.SP_PATHS.format(most, 1) for most in (4, 8, 15)]
            for query in tries if id == "path" else [self.POKEC[id]]:
                if found := self.rows(query, **given):
                    return [[[node["number"] for node in path.nodes]] for (path,) in found]
            return []
        if id == "add_big":
            given = {"id": next(self.new_ids)}
        return super().pokec(id, given)

    def distance(self, source: int, target: int) -> int | None:
        # The procedure wants a limit on the steps, and a high one makes it look at many more
        # paths, up to an error. 16 is the most it takes.
        for most in (4, 8, 16):
            query = self.TEXT["shortest_path"]
            if found := self.rows(query, source=source, target=target, most=most):
                return found[0][0]
        return None

    def write_one(self, row: dict) -> None:
        # CREATE finds the node at the other end by its id and leaves the rest of it alone.
        try:
            self.rows(
                "CREATE (:Person {id: $id, name: $name, age: $age, city: $city, number: $id})"
                "-[:KNOWS {since: $since}]->({id: $friend})",
                **row,
            )
        except TransientError as error:
            raise Retry from error

    def write_many(self, rows: list[dict]) -> None:
        raise Unsupported(
            "No statement adds many people with their properties and relationships at once, and "
            "a transaction takes only one statement."
        )

    def close(self) -> None:
        self.session.close()


class HydraDB(System):
    name = "HydraDB"
    version = "0.6.0"
    kind = "server"
    client = "Bolt, neo4j 6.4.1 for Python"
    faster_client = "neo4j-rust-ext==6.4.1.0"
    loader = "UNWIND batches of 1,000 over Bolt, people first; ids are always indexed"
    defaults = (
        "A write is in the object store before it is confirmed, but on the local directory used "
        "here it is not synced to disk, so a power loss can lose it."
    )
    sync = "none"
    synced = "There is no setting that syncs the local directory store to disk."
    note = (
        "Each person also holds a copy of the id, because sum() refuses the id. Shortest paths "
        "use algo.SPpaths, which looks at most 16 steps far. It wants a limit, so the client asks "
        "for paths of up to 4 steps, then 8, then 16. Its limit of 30 seconds for a query is "
        "raised."
    )

    @contextmanager
    def running(self, folder, synced):
        token = folder / "token"
        token.write_text(TOKEN + "\n")
        folder.chmod(0o755)
        token.chmod(0o644)
        options = ["-v", f"{token}:/run/secrets/auth-token:ro"]
        for key, value in SETTINGS.items():
            options += ["-e", f"{key}={value}"]
        with container(IMAGE, *options, ports=(7687,)) as self.box:
            self.address = f"bolt://127.0.0.1:{port_of(self.box, 7687)}"
            self.reconnect()
            with self.driver:
                wait_until(lambda: self.driver.verify_connectivity() is None, 60)
                yield

    def reconnect(self):
        self.driver = GraphDatabase.driver(
            self.address, auth=("neo4j", TOKEN), notifications_min_severity="OFF"
        )

    def load(self, people, knows):
        with self.driver.session() as session:
            with people.open() as source:
                for rows in batches(csv.DictReader(source)):
                    rows = [row | {"id": int(row["id"]), "age": int(row["age"])} for row in rows]
                    session.run(PEOPLE, rows=rows).consume()
            with knows.open() as source:
                numbered = enumerate(csv.DictReader(source))
                for found in batches(numbered):
                    rows = [{k: int(v) for k, v in row.items()} | {"id": i} for i, row in found]
                    session.run(KNOWS, rows=rows).consume()

    def connect(self):
        return Session(self.driver)

    def disk(self):
        return size_inside(self.box, "/tmp")


SYSTEM = HydraDB
