# /// script
# requires-python = ">=3.12"
# dependencies = ["pyoxigraph==0.5.14"]
# ///
"""Oxigraph, as a library inside the program. It stores RDF, so a person is an IRI that ends in the
id, and the year of a relationship belongs to a node that stands for its triple."""

import csv
from contextlib import contextmanager

from pyoxigraph import RdfFormat, Store

from bench.system import Client, System, Unsupported, folder_size

BASE = "http://people.example/"
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
INTEGER = "http://www.w3.org/2001/XMLSchema#integer"
PREFIXES = f"PREFIX : <{BASE}> PREFIX rdf: <{RDF}> "

PEOPLE = "SELECT (COUNT(?p) AS ?n) (SUM(?age) AS ?s) { ?p a :Person ; :age ?age }"
KNOWS = (
    "SELECT (COUNT(?r) AS ?n) (SUM(?since) AS ?s) "
    "{ ?r rdf:reifies <<( ?a :knows ?b )>> ; :since ?since }"
)
LOOKUP = "SELECT ?name ?age ?city {{ {person} :name ?name ; :age ?age ; :city ?city }}"
WITHIN = (
    "SELECT (COUNT(?b) AS ?n) (SUM(?id) AS ?s) {{ "
    "{{ SELECT DISTINCT ?b {{ {person} {path} ?b FILTER(?b != {person}) }} }} ?b :id ?id }}"
)
BY_CITY = (
    "SELECT ?city (COUNT(?p) AS ?n) (SUM(?age) AS ?s) {{ ?p :age ?age ; :city ?city "
    "FILTER(?age >= {low} && ?age < {high}) }} GROUP BY ?city ORDER BY ?city"
)
ADD = (
    "INSERT {{ ?p a :Person ; :id ?id ; :name ?name ; :age ?age ; :city ?city ; "
    ":knows ?friend {{| :since ?since |}} }} "
    "WHERE {{ VALUES (?p ?id ?name ?age ?city ?friend ?since) {{ {rows} }} ?friend a :Person }}"
)


def iri(id: int) -> str:
    return f"<{BASE}person/{int(id)}>"


def text(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


class Graph(Client):
    """One store that all threads share. The library has no parameters for updates, and those for
    queries do not work for a variable that is not in the answer, so values are in the text."""

    def __init__(self, store: Store):
        self.store = store

    def rows(self, query: str) -> list[list]:
        return [
            [int(cell.value) if cell.datatype.value == INTEGER else cell.value for cell in row]
            for row in self.store.query(PREFIXES + query)
        ]

    def totals(self):
        return [*self.rows(PEOPLE)[0], *self.rows(KNOWS)[0]]

    def lookup(self, id):
        [row] = self.rows(LOOKUP.format(person=iri(id)))
        return row

    def within(self, id, steps):
        path = ":knows" + "/:knows?" * (steps - 1)
        [row] = self.rows(WITHIN.format(person=iri(id), path=path))
        return row

    def by_city(self, low, high):
        return self.rows(BY_CITY.format(low=int(low), high=int(high)))

    def distance(self, source, target):
        raise Unsupported(
            "SPARQL has no shortest path query, and a query cannot return how many steps a "
            "property path took."
        )

    def write_one(self, row):
        self.write_many([row])

    def write_many(self, rows):
        """One update is one transaction."""
        found = " ".join(
            f"({iri(row['id'])} {int(row['id'])} {text(row['name'])} {int(row['age'])} "
            f"{text(row['city'])} {iri(row['friend'])} {int(row['since'])})"
            for row in rows
        )
        self.store.update(PREFIXES + ADD.format(rows=found))


class Oxigraph(System):
    name = "Oxigraph"
    version = "0.5.14"
    kind = "embedded"
    client = "Python library, pyoxigraph 0.5.14, queries in SPARQL"
    loader = "Store.bulk_load() from N-Triples, then Store.optimize()"
    defaults = "A commit is written but not synced to disk, so a power loss can undo it."
    sync = "none"
    synced = (
        "No setting syncs each commit. The program can call Store.flush() to write everything out."
    )
    note = (
        "It stores RDF, which has no properties on relationships. The year of each one is a triple "
        "about the relationship, as RDF 1.2 allows, so a relationship takes three triples. "
        "People are found by their IRI, which ends in the id."
    )

    def convert(self, people, knows, folder):
        file = folder / "graph.nt"
        with file.open("w") as target, people.open() as source, knows.open() as links:
            for row in csv.DictReader(source):
                person = iri(row["id"])
                target.write(f"{person} <{RDF}type> <{BASE}Person> .\n")
                for key in ("id", "age"):
                    target.write(f'{person} <{BASE}{key}> "{row[key]}"^^<{INTEGER}> .\n')
                for key in ("name", "city"):
                    target.write(f"{person} <{BASE}{key}> {text(row[key])} .\n")
            for number, row in enumerate(csv.DictReader(links)):
                link = f"<{BASE}knows/{number}>"
                triple = f"{iri(row['source'])} <{BASE}knows> {iri(row['target'])}"
                target.write(f"{triple} .\n{link} <{RDF}reifies> <<( {triple} )>> .\n")
                target.write(f'{link} <{BASE}since> "{row["since"]}"^^<{INTEGER}> .\n')
        return file, file

    @contextmanager
    def running(self, folder, synced):
        self.folder = folder
        self.store = Store(str(folder))
        yield

    def load(self, graph, _):
        self.store.bulk_load(path=str(graph), format=RdfFormat.N_TRIPLES)
        self.store.optimize()

    def connect(self):
        return Graph(self.store)

    def disk(self):
        self.store.flush()
        return folder_size(self.folder)


SYSTEM = Oxigraph
