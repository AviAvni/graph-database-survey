# /// script
# requires-python = ">=3.12"
# dependencies = ["overgraph==0.18.2"]
# ///
"""Confirms OverGraph features by running them. The only Linux wheel is for x86-64:
uv run probes/probe_overgraph.py"""

import datetime
import importlib.metadata
import itertools
import tempfile
from pathlib import Path

from common import main, probe, refused, wait_until
from overgraph import OverGraph

VERSION = "0.18.2"
names = (f"probe{i}" for i in itertools.count())
folder: Path


def graph(*setup: str, path: Path | None = None, **options) -> OverGraph:
    """A database, new unless a path is given, after running the setup queries."""
    new = OverGraph.open(str(path or folder / next(names)), **options)
    for query in setup:
        new.execute_gql(query)
    return new


def rows(on: OverGraph, query: str) -> list[list]:
    return [list(row.values()) for row in on.execute_gql(query, allow_full_scan=True)["rows"]]


def chain(length: int = 5) -> tuple[OverGraph, list[int]]:
    """Nodes 1 to length, each linked to the next."""
    g = graph()
    ids = [g.upsert_node("N", str(i), props={"i": i}) for i in range(1, length + 1)]
    for a, b in itertools.pairwise(ids):
        g.upsert_edge(a, b, "R")
    return g, ids


def listening() -> int:
    """The number of TCP ports this machine is listening on."""
    lines = []
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        lines += Path(table).read_text().splitlines()[1:]
    return sum(line.split()[3] == "0A" for line in lines)


@probe
def property_graph():
    g = graph("CREATE (:A {elementKey: 'a', x: 1})-[:R {y: 2}]->(:B {elementKey: 'b'})")
    assert rows(g, "MATCH (a:A)-[r:R]->(:B) RETURN a.x, r.y") == [[1, 2]]


@probe
def typed_schema():
    g = graph()
    rule = {"name": {"required": True, "types": ["string"]}}
    g.set_node_schema("City", {"properties": rule})
    g.upsert_node("City", "a", props={"name": "Malmö"})
    refused(lambda: g.upsert_node("City", "b", props={"name": 5}), "expected type")


@probe
def constraints():
    g = graph("CREATE (:P {elementKey: 'a'})")
    refused(lambda: g.execute_gql("CREATE (:P {elementKey: 'a'})"), "already")
    rule = {"age": {"required": True, "types": ["int"]}}
    g.set_node_schema("Q", {"properties": rule})
    refused(lambda: g.upsert_node("Q", "b", props={}), "required property")
    # Uniqueness covers the built-in key only, not a property.
    g.execute_gql("CREATE (:P {elementKey: 'x', mail: 'm'}), (:P {elementKey: 'y', mail: 'm'})")
    assert rows(g, "MATCH (p:P) WHERE p.mail = 'm' RETURN count(p)") == [[2]]


@probe
def nested_values():
    g = graph()
    value = {"list": [1, {"deep": [2]}]}
    node = g.upsert_node("A", "a", props={"m": value})
    assert g.get_node(node).props == {"m": value}


@probe
def temporal_spatial():
    g = graph("CREATE (:A {elementKey: 'a'})")
    day = datetime.date(2026, 12, 27)
    refused(lambda: g.upsert_node("A", "b", props={"d": day}), "unsupported property value type")
    for call in ("date('2026-12-27')", "point({x: 1, y: 2})"):
        refused(lambda c=call: rows(g, f"MATCH (a:A) RETURN {c}"), "is not supported")


@probe
def opencypher():
    g = graph("CREATE (:N {elementKey: '1', i: 1}), (:N {elementKey: '2', i: 2})")
    assert rows(g, "MATCH (n:N) WHERE n.i > 1 SET n.i = 3 RETURN n.i") == [[3]]
    refused(lambda: rows(g, "UNWIND [1, 2] AS v RETURN sum(v)"), "UNWIND is not supported")


@probe
def gql():
    g, _ = chain()
    assert rows(g, "MATCH (a:N {i: 1})-[:R]->(b) RETURN b.i") == [[2]]
    # INSERT and path selectors are part of the GQL standard.
    refused(lambda: g.execute_gql("INSERT (:N {elementKey: 'z'})"), "parse error")
    selector = "MATCH ANY SHORTEST (a)-[:R]->{1,3}(b) RETURN b"
    refused(lambda: rows(g, selector), "shortest-path pattern syntax is not supported")


@probe
def variable_length_paths():
    g, _ = chain()
    assert rows(g, "MATCH (:N {i: 1})-[:R*1..3]->(b) RETURN b.i ORDER BY b.i") == [[2], [3], [4]]
    refused(lambda: rows(g, "MATCH (:N {i: 1})-[:R*]->(b) RETURN b.i"), "finite upper bound")


@probe
def shortest_paths():
    g, ids = chain()
    query = (
        "MATCH (a:N {i: 1}) MATCH (b:N {i: 5})"
        " MATCH p = shortestPath((a)-[:R*1..8]->(b)) RETURN length(p)"
    )
    assert rows(g, query) == [[4]]
    # A direct road that is heavier than the four steps.
    g.upsert_edge(ids[0], ids[4], "ROAD", weight=10.0)
    found = g.shortest_path(ids[0], ids[4], weight_field="weight")
    assert found.nodes == ids and found.total_cost == 4.0, found


@probe
def user_functions():
    g = graph("CREATE (:N {elementKey: 'a'})")
    refused(lambda: rows(g, "CALL db.labels()"), "CALL/procedure syntax is not supported")
    refused(lambda: rows(g, "MATCH (n) RETURN mine(n)"), "function 'mine' is not supported")


@probe
def graph_algorithms():
    g, ids = chain(3)
    alone = g.upsert_node("N", "alone")
    assert g.connected_components() == {**dict.fromkeys(ids, ids[0]), alone: alone}
    ranked = g.personalized_pagerank([ids[0]])
    assert ranked.node_ids[0] == ids[0] and alone not in ranked.node_ids
    # Community detection is not there.
    missing = ("louvain", "label_propagation", "betweenness", "pagerank", "triangle_count")
    assert not [name for name in missing if hasattr(g, name)]


def vectors() -> tuple[OverGraph, Path, list[int]]:
    path = folder / next(names)
    g = graph(path=path, dense_vector_dimension=2, dense_vector_metric="euclidean")
    ids = [
        g.upsert_node("D", key, dense_vector=vector)
        for key, vector in (("a", [1.0, 0.0]), ("b", [0.0, 9.0]), ("c", [1.0, 0.1]))
    ]
    g.upsert_edge(ids[0], ids[1], "R")
    return g, path, ids


@probe
def vector_index():
    g, path, ids = vectors()
    g.flush()
    assert list(path.rglob("dense_hnsw_graph.dat")), "no HNSW index was built"
    assert g.vector_search("dense", 1, dense_query=[1.0, 0.1])[0].node_id == ids[2]


@probe
def graph_vector_queries():
    g, _, ids = vectors()
    near = g.vector_search(
        "dense", 3, dense_query=[1.0, 0.1], scope_start_node_id=ids[0], scope_max_depth=1
    )
    # The closest vector is left out: no road leads to it.
    assert [hit.node_id for hit in near] == [ids[0], ids[1]]


@probe
def full_text_index():
    g = graph()
    index = "CREATE FULLTEXT INDEX words FOR (d:D) ON EACH [d.t]"
    refused(lambda: g.execute_gql(index), "fulltext index declarations are not supported")


@probe
def property_indexes():
    g, _ = chain()
    query = "MATCH (n:N) WHERE n.i > 3 RETURN n.i"
    plan = lambda: str(g.explain_gql(query, allow_full_scan=True))  # noqa: E731
    assert "PropertyRangeIndex" not in plan()
    g.ensure_node_property_index(
        "N", {"kind": "range", "fields": [{"source": "property", "key": "i"}]}
    )
    wait_until(lambda: g.list_node_property_indexes()[0].state == "ready")
    assert "PropertyRangeIndex" in plan()
    assert rows(g, query) == [[4], [5]]


@probe
def query_plans():
    g, _ = chain()
    plan = g.explain_gql("MATCH (n:N) WHERE n.i = 1 RETURN n.i", allow_full_scan=True)
    assert plan["read"]["pushed_down"] == ["n.i = Int(1)"], plan["read"]


@probe
def acid():
    path = folder / next(names)
    g = graph(path=path)
    undone = g.begin_write_txn()
    undone.upsert_node("T", "a")
    undone.upsert_node("T", "b")
    undone.rollback()
    assert rows(g, "MATCH (t:T) RETURN count(t)") == [[0]]
    kept = g.begin_write_txn()
    kept.upsert_node("T", "c")
    kept.upsert_node("T", "d")
    kept.commit()
    # Not durable by default: commits are synced later, in groups.
    assert g.stats().wal_sync_mode == "group-commit"
    g.close()
    assert rows(graph(path=path), "MATCH (t:T) RETURN count(t)") == [[2]]


@probe
def concurrent_writers():
    g = graph()
    first, second = g.begin_write_txn(), g.begin_write_txn()
    first.upsert_node("S", "a")
    second.upsert_node("S", "b")
    first.commit()
    second.commit()
    assert rows(g, "MATCH (s:S) RETURN count(s)") == [[2]]
    # Two writers of one node: the later commit loses.
    first, second = g.begin_write_txn(), g.begin_write_txn()
    first.upsert_node("S", "a", props={"v": 1})
    second.upsert_node("S", "a", props={"v": 2})
    first.commit()
    refused(second.commit, "conflict")


@probe
def durability_settings():
    for mode, shown in (("immediate", "immediate"), ("group_commit", "group-commit")):
        assert graph(wal_sync_mode=mode).stats().wal_sync_mode == shown
    refused(lambda: graph(wal_sync_mode="other"), "wal_sync_mode")


@probe
def on_disk():
    path = folder / next(names)
    graph("CREATE (:N {elementKey: 'a'})", path=path).close()
    assert rows(graph(path=path), "MATCH (n:N) RETURN count(n)") == [[1]]


@probe
def embedded():
    # The engine is a library inside this Python process.
    assert importlib.metadata.version("overgraph") == VERSION
    maps = Path("/proc/self/maps").read_text()
    assert "overgraph" in maps, "the engine is not loaded here"


@probe
def server():
    before = listening()
    g = graph("CREATE (:N {elementKey: 'a'})")
    assert listening() == before
    assert not [name for name in dir(g) if "serve" in name or "listen" in name]


@probe
def command_line():
    files = importlib.metadata.files("overgraph")
    assert importlib.metadata.entry_points().select(module="overgraph").names == set()
    assert not [file for file in files if "bin/" in str(file)]


@probe
def export():
    g, ids = chain(3)
    g.execute_gql("MATCH (n:N) SET n.secret = 'kept out'")
    out = g.export_adjacency()
    assert list(out.node_ids) == ids and out.node_labels == ["N"] and len(out.edges) == 2
    # Ids, labels and weights only, and nothing is written to a file.
    assert sorted(n for n in dir(out) if not n.startswith("_")) == [
        "edge_labels",
        "edges",
        "node_ids",
        "node_label_indexes",
        "node_labels",
    ]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary)
        main("OverGraph", VERSION)
