# /// script
# requires-python = ">=3.12"
# dependencies = ["pyoxigraph==0.5.14"]
# ///
"""Oxigraph, as a library inside the program. It stores RDF, so a person is an IRI that ends in the
id, and the year of a relationship belongs to a node that stands for its triple."""

import csv
from contextlib import contextmanager
from string import Template

from pyoxigraph import RdfFormat, Store

from bench.system import Client, System, Unsupported, folder_size

BASE = "http://people.example/"
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
INTEGER = "http://www.w3.org/2001/XMLSchema#integer"
NUMBERS = {INTEGER: int, INTEGER.replace("integer", "decimal"): float}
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


# The questions about Pokec. Values are put into the text, where the queries say $id and so on.
def person(name: str = "id") -> str:
    return f"<{BASE}person/${name}>"


DETAILS = ":id ?id ; :name ?name ; :age ?age ; :city ?city"
SELECT_DETAILS = "SELECT ?id ?name ?age ?city"
ME, SOURCE, TARGET = person(), person("source"), person("target")
AGES = "SELECT ?age (COUNT(?p) AS ?n) {{ ?p a :Person ; :age ?age {} }} GROUP BY ?age"
# A pattern may use one relationship in two places, which the question does not allow. These
# conditions are about the paths of three and four steps.
EXACT = {
    1: f"{ME} :knows ?b .",
    2: f"{ME} :knows ?b . ?b :knows ?c .",
    3: f"{ME} :knows ?b . ?b :knows ?c . ?c :knows ?d . FILTER(?c != {ME} || ?d != ?b)",
    4: f"{ME} :knows ?b . ?b :knows ?c . ?c :knows ?d . ?d :knows ?e . "
    f"FILTER((?c != {ME} || ?d != ?b) && (?d != ?b || ?e != ?c) && (?d != {ME} || ?e != ?b))",
}
ADULTS = "FILTER(?age >= 18)"


def exactly(steps: int, adults: bool) -> str:
    only = f" ; :age ?age {ADULTS}" if adults else " ."
    distinct = "DISTINCT " if steps > 1 else ""
    return f"SELECT {distinct}?id {{ {EXACT[steps]} ?{'bcde'[steps - 1]} :id ?id{only} }}"


def up_to(steps: int, adults: bool, details: bool) -> str:
    path = ":knows" + "/:knows?" * (steps - 1)
    wanted = DETAILS if details else ":id ?id" + (" ; :age ?age" if adults else "")
    return (
        f"{SELECT_DETAILS if details else 'SELECT ?id'} {{ "
        f"{{ SELECT DISTINCT ?n {{ {ME} {path} ?n }} }} ?n {wanted} "
        f"{ADULTS if adults else ''} }}"
    )


BIG = (
    "a :L1, :L2, :L3, :L4, :L5, :L6, :L7 ; :p1 true ; :p2 42 ; "
    ':p3 "A text that is somewhat longer than the other one" ; :p4 "A short text" ; '
    ":p5 234.434e0 ; :p6 11.11e0 ; :p7 false"
)
POKEC = {
    "person": f"SELECT ?id ?name ?age ?city {{ {ME} {DETAILS} }}",
    "person_later": f"{SELECT_DETAILS} {{ ?p a :Person ; {DETAILS} FILTER(?id = $id) }}",
    "any_friend": f"{SELECT_DETAILS} {{ {ME} :knows ?n . ?n {DETAILS} }} LIMIT 1",
    "ages": AGES.format(""),
    "ages_adults": AGES.format(ADULTS),
    "ages_distinct": "SELECT (COUNT(DISTINCT ?age) AS ?n) { ?p a :Person ; :age ?age }",
    # Whatever has an id, as the question names no label.
    "count": "SELECT (COUNT(?n) AS ?nodes) (COUNT(?age) AS ?ages) "
    "{ ?n :id ?id OPTIONAL { ?n :age ?age } }",
    "age_range": "SELECT (MIN(?age) AS ?low) (MAX(?age) AS ?high) (AVG(?age) AS ?mean) "
    "{ ?n :age ?age }",
    **{f"exact_{steps}": exactly(steps, False) for steps in EXACT},
    **{f"exact_{steps}_adults": exactly(steps, True) for steps in EXACT},
    "up_to_2": up_to(2, False, False),
    "up_to_2_adults": up_to(2, True, False),
    "up_to_2_details": up_to(2, False, True),
    "up_to_2_adults_details": up_to(2, True, True),
    "up_to_3_adults_details": up_to(3, True, True),
    "up_to_4_adults_details": up_to(4, True, True),
    "mutual": f"SELECT ?out ?id ?back {{ {ME} :knows ?m {{| :since ?out |}} . "
    f"?m :knows {ME} {{| :since ?back |}} . ?m :id ?id }}",
    # The fourth relationship runs from ?n to ?d.
    "pattern": f"{SELECT_DETAILS} {{ {EXACT[3]} ?n :knows ?d . "
    f"FILTER(?n != ?c && (?n != ?b || ?d != ?c) && (?n != {ME} || ?d != ?b)) "
    f"?n {DETAILS} }} LIMIT 1",
    # The middle is not bound where the two know each other directly.
    "all_paths": f"SELECT ?middle {{ {{ {SOURCE} :knows {TARGET} }} UNION "
    f"{{ {SOURCE} :knows ?m . ?m :knows {TARGET} . ?m :id ?middle "
    f"FILTER NOT EXISTS {{ {SOURCE} :knows {TARGET} }} }} }}",
    # Two blank nodes have no type and no property.
    "add_pattern": "INSERT DATA { [] :meets [] }",
    "add_big": f"INSERT DATA {{ [] {BIG} }}",
    # A blank node in the template is a new one for each value.
    "add_100_big": f"INSERT {{ [] {BIG} }} "
    f"WHERE {{ VALUES ?x {{ {' '.join(map(str, range(1, 101)))} }} }}",
    "add_friend_only": "INSERT { ?a :calls ?b } "
    f"WHERE {{ VALUES (?a ?b) {{ ({SOURCE} {TARGET}) }} ?a a :Person . ?b a :Person }}",
    "change": f"INSERT {{ ?p :extra -1 }} WHERE {{ VALUES ?p {{ {ME} }} ?p a :Person }}",
    "change_any": "INSERT { ?n :extra -1 } WHERE { ?n :id $id }",
}
PROOFS = {
    "add_pattern": "SELECT (COUNT(*) AS ?n) { ?a :meets ?b }",
    "add_big": "SELECT (COUNT(?n) AS ?c) (SUM(?p2) AS ?s) { ?n a :L1, :L7 ; :p2 ?p2 }",
    "add_friend_only": "SELECT (COUNT(*) AS ?n) (SUM(?x) AS ?s) (SUM(?y) AS ?t) "
    "{ ?a :calls ?b . ?a :id ?x . ?b :id ?y }",
    "change": "SELECT (COUNT(?n) AS ?c) (SUM(?id) AS ?s) { ?n a :Person ; :extra -1 ; :id ?id }",
}
PROOFS["add_100_big"] = PROOFS["add_big"]
PROOFS["change_any"] = PROOFS["change"]
NO_PATH = (
    "SPARQL has no shortest path query, and a property path does not give back the people that it "
    "passed."
)
NO_ANSWER = "A SPARQL update gives nothing back, so this would take a second request."
UNSUPPORTED = {
    "path": NO_PATH,
    "path_adults": NO_PATH,
    "add_person": NO_ANSWER,
    "add_friend": NO_ANSWER,
    "add_empty": "A node exists only as part of a triple, so there is none without a type or "
    "a property.",
}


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

    def pokec(self, id, given):
        if id in UNSUPPORTED:
            raise Unsupported(UNSUPPORTED[id])
        query = Template(POKEC[id]).substitute({k: int(v) for k, v in given.items()})
        if query.startswith("INSERT"):
            self.store.update(PREFIXES + query)
            return []
        found = [
            [cell and NUMBERS.get(cell.datatype.value, str)(cell.value) for cell in row]
            for row in self.store.query(PREFIXES + query)
        ]
        if id == "all_paths":
            ends = given["source"], given["target"]
            return [[[ends[0], *([middle] if middle else []), ends[1]]] for [middle] in found]
        return found

    def pokec_proof(self, id):
        if id in UNSUPPORTED:
            raise Unsupported(UNSUPPORTED[id])
        return self.rows(PROOFS[id])[0]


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
