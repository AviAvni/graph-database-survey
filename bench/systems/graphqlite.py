# /// script
# requires-python = ">=3.12"
# dependencies = ["graphqlite==1.0.0"]
# ///
"""GraphQLite, an extension of SQLite, which is a library inside the program."""

import csv
import re
import sqlite3
from contextlib import contextmanager

import graphqlite

from bench import pokec
from bench.system import (
    CYPHER,
    CypherClient,
    Retry,
    System,
    Unsupported,
    folder_size,
    in_portions,
    numbers,
)

# The bulk import keeps a node's id as text, so ids are passed as text and turned back into numbers
# to add them up.
ONE_STEP = (
    "MATCH (a:Person {id: $id})-[:KNOWS]->(b:Person) WHERE b.id <> $id "
    "WITH DISTINCT b RETURN count(b), sum(toInteger(b.id))"
)
# A breadth-first search, one of the graph algorithms that come with GraphQLite.
MORE_STEPS = (
    "CALL bfs($id, {}) YIELD user_id WITH user_id WHERE user_id <> $id "
    "RETURN count(user_id), sum(toInteger(user_id))"
)
# The reference's WITH and UNWIND work, but the person is then not found by the index.
ADD = (
    "MATCH (friend:Person {id: $friend}) "
    "CREATE (:Person {id: $id, name: $name, age: $age, city: $city})"
    "-[:KNOWS {since: $since}]->(friend)"
)


def open_database(path: str, synced: bool) -> graphqlite.Graph:
    graph = graphqlite.Graph(path)
    database = graph.connection.sqlite_connection
    database.isolation_level = None  # transactions are opened here, not by Python
    if synced:
        database.execute("PRAGMA synchronous = EXTRA")
    journal = database.execute("PRAGMA journal_mode").fetchone()[0]
    level = database.execute("PRAGMA synchronous").fetchone()[0]
    assert (journal, level) == ("delete", 3 if synced else 2), (journal, level)
    return graph


class Connection(CypherClient):
    TEXT = CYPHER | {
        "steps_1": ONE_STEP,
        "steps_2": MORE_STEPS.format(2),
        "steps_3": MORE_STEPS.format(3),
        "shortest_path": "CALL dijkstra($source, $target) YIELD distance, found "
        "RETURN distance, found",
    }

    POKEC = {
        "path": "CALL dijkstra($source, $target) YIELD path, distance, found "
        "WITH path, distance, found WHERE found AND distance <= 15 RETURN path",
        "path_adults": Unsupported(
            "Its shortest path search has no condition on the people along the way."
        ),
    }
    POKEC_PROOFS = {
        id: re.sub(r"sum\((\w)\.id\)", r"sum(toInteger(\1.id))", query)
        for id, query in pokec.PROOFS.items()
    }

    def __init__(self, path: str, synced: bool, algorithms: bool = True):
        self.graph = open_database(path, synced)
        self.database = self.graph.connection.sqlite_connection
        if algorithms:  # they work on a copy of the graph in memory, one for each connection
            self.database.execute("SELECT gql_load_graph()").fetchone()

    def rows(self, query: str, **parameters) -> list[list]:
        found = self.graph.connection.cypher(query, parameters or None)
        return [list(row.values()) for row in found]

    def pokec(self, id, given):
        return numbers(super().pokec(id, {name: str(value) for name, value in given.items()}))

    def lookup(self, id):
        return super().lookup(str(id))

    def within(self, id, steps):
        return super().within(str(id), steps)

    def distance(self, source, target):
        [[distance, found]] = self.rows(
            self.TEXT["shortest_path"], source=str(source), target=str(target)
        )
        return distance if found else None

    def write_many(self, rows):
        try:
            # IMMEDIATE takes the write lock at the start, waiting for it if necessary.
            self.database.execute("BEGIN IMMEDIATE")
            for row in rows:
                self.rows(ADD, **row | {"id": str(row["id"]), "friend": str(row["friend"])})
            self.database.execute("COMMIT")
        except sqlite3.Error as error:
            if self.database.in_transaction:
                self.database.execute("ROLLBACK")
            # The documentation says to run a write again that found the database locked.
            if getattr(error, "retryable", False) or "locked" in str(error):
                raise Retry from error
            raise

    def write_one(self, row):
        self.write_many([row])

    def close(self) -> None:
        self.graph.close()


class GraphQLite(System):
    name = "GraphQLite"
    version = "1.0.0"
    kind = "embedded"
    client = "Python library, graphqlite 1.0.0"
    loader = "its bulk insert methods for Python, which need no index to be created"
    defaults = (
        "Commits are synced, but SQLite says a power loss right after one can still undo it "
        "on some file systems."
    )
    sync = "option"
    synced = "PRAGMA synchronous = EXTRA, which SQLite advises for its default rollback journal."
    note = (
        "Traversals of two and three steps and shortest paths use its graph algorithms, on a copy "
        "of the graph that a connection loads into memory when it opens. Several clients at once "
        "do not need such copies and open without them. A batch is 1,000 "
        "CREATE statements in one transaction, because UNWIND does not use the index."
    )

    @contextmanager
    def running(self, folder, synced):
        self.folder, self.synced_commits = folder, synced
        self.path = str(folder / "people.db")
        yield

    def load(self, people, knows):
        with people.open(newline="") as file:
            nodes = [
                (
                    row["id"],
                    {"name": row["name"], "age": int(row["age"]), "city": row["city"]},
                    "Person",
                )
                for row in csv.DictReader(file)
            ]
        graph = open_database(self.path, self.synced_commits)
        # The same two steps as insert_graph_bulk(), which wants all relationships in one list.
        ids = graph.insert_nodes_bulk(nodes)
        with knows.open(newline="") as file:
            for rows in in_portions(csv.DictReader(file)):
                edges = [
                    (row["source"], row["target"], {"since": int(row["since"])}, "KNOWS")
                    for row in rows
                ]
                graph.insert_edges_bulk(edges, ids)
        graph.close()

    def connect(self):
        return Connection(self.path, self.synced_commits)

    @contextmanager
    def many_clients(self):
        """Without copies of the graph, which no request of several clients needs. With 64 of them,
        about half of the runs ended with "munmap_chunk(): invalid pointer" or the like."""
        yield lambda: Connection(self.path, self.synced_commits, algorithms=False)

    def disk(self):
        return folder_size(self.folder)


SYSTEM = GraphQLite
