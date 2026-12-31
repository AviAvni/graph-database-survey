# /// script
# requires-python = ">=3.12"
# ///
"""Confirms capillary features by running them. capillary is a library for the language Blood, so
this downloads the released Blood compiler and builds a small program that uses capillary.
That needs clang and Linux on x86-64 or arm64: uv run probes/probe_capillary.py"""

import itertools
import json
import os
import platform
import subprocess
import tarfile
import tempfile
import time
from functools import cache
from pathlib import Path

from common import download, main, probe, refused

VERSION = "0.2.0"
BLOOD = "0.0.25"
TOOLCHAINS = {
    "x86_64": ("x86_64", "0c5e90877eda2a174500dbe02f37b35b0c5e771a7e60919b3eb42cb517fd7e84"),
    "aarch64": ("arm64", "68a0dd09f4386ee8a39c4120857e015fc94afa1830ca98341bb7a0fb294b2249"),
}
PACKAGE = """
Package {
    name: "probe"
    entry: "probe.main"
    deps: [
        Dep {
            name: "capillary"
            source: .Git { url: "https://github.com/MiraBuildsAI/capillary.git", tag: "v0.2.0" }
            caps: [.Clock, .Fs, .Random, .Scheduler]
        }
    ]
    grants: [Grant { via: ["capillary", "kv"], caps: [.Fs] }]
    toolchain: "0.0.25"
}
"""
# Pins what is fetched: Blood refuses a package whose contents don't have this hash.
LOCK = """
Lock {
  deps: [
    LockedDep {
      name: "capillary"
      url: "https://github.com/MiraBuildsAI/capillary.git"
      version: "0.2.0"
      ref: "refs/tags/v0.2.0"
      commit: "1141ffaaf9e434cb96fe58a3e076009872efe549"
      hash: "blake3:2ad40be33153668c5967ec6d577bdf9c9c8e09e846418a3c3e4dbe6b36984b67"
      deps: ["csv", "kv"]
      caps: [.Clock, .Fs, .Random, .Scheduler]
    }
    LockedDep {
      name: "csv"
      url: "https://github.com/anomalyco/blood.git"
      version: "0.1.0"
      ref: "refs/tags/v0.0.25"
      commit: "427981f4d5a53da52eaa1f70b75170bd23c2de46"
      hash: "blake3:559662065be04fd56d916ddb8290bda9bd4820d7a2da4c6f4e2ba7c35fb49d65"
      path: "pkg/csv"
    }
    LockedDep {
      name: "kv"
      url: "https://github.com/anomalyco/blood.git"
      version: "0.1.0"
      ref: "refs/tags/v0.0.25"
      commit: "427981f4d5a53da52eaa1f70b75170bd23c2de46"
      hash: "blake3:dedd98c6fabe3ceabe14b6c2ca57e55202c6ffeabf9b3885c8b6a5f0acbc798a"
      path: "pkg/kv"
      caps: [.Fs]
    }
  ]
}
"""
# Runs one request after the other on one graph.
PROGRAM = r"""
/// Runs capillary for the probes: one request and one reply per line, each in JSON.
namespace probe

@derive(std.Json)
struct Rule { kind: str, label: str, name: str }

@derive(std.Json)
struct Pair { first: str, second: str }

@derive(std.Json)
struct Request {
    op: str
    text: str
    path: str
    params: Vec<capillary.Param>
    rules: Vec<Rule>
    without: Vec<str>
    pairs: Vec<Pair>
}

@derive(std.Json)
struct Reply { error: str, table: Option<capillary.Table>, texts: Vec<str> }

struct Undo {}

fn say(move reply: Reply) needs { std.sys.Stdio } fails { std.sys.IoError } {
    std.sys.Stdio.write_out("${std.json.encode(reply)}\n")?
}

fn done() -> Reply { Reply { error: "", table: .None, texts: [] } }

fn texts(move found: Vec<str>) -> Reply { Reply { error: "", table: .None, texts: move found } }

fn refusal(move why: str) -> Reply { Reply { error: move why, table: .None, texts: [] } }

fn line(mut into: std.bytes.Bytes, mut rest: std.bytes.Bytes) -> bool
    needs { std.sys.Stdio }
    fails { std.sys.IoError }
{
    into.clear()
    while true {
        let data = rest.view_of()
        let end = std.bytes.find_byte(data, 0, data.len, '\n')
        if end < data.len {
            into.push_bytes(data[0..end])
            let left = std.bytes.Bytes.new()
            left.push_bytes(data[end + 1..data.len])
            rest = move left
            return true
        }
        if std.sys.Stdio.read_in(mut rest)? == 0 { return false }
    }
    false
}

fn answer(mut g: capillary.Graph, r: Request) -> Reply
    needs { std.sys.Fs, std.sys.Clock, std.tasks.Tasks }
    fails { capillary.Error, capillary.TextError, capillary.LoadError }
{
    match r.op.clone() {
        "read" => Reply { error: "", table: .Some(g.read(r.text, r.params)?), texts: [] }
        "write" => {
            let written = g.write(r.text, r.params)?
            Reply { error: "", table: .Some(written.answer.clone()), texts: [] }
        }
        "rules" => {
            let rules: Vec<capillary.Rule> = []
            for rule in r.rules {
                let (label, name) = (rule.label.clone(), rule.name.clone())
                let once = rule.kind == "once"
                rules.push(if once { .Once(label, name) } else { .Needed(label, name) })
            }
            g.set_rules(rules)?
            done()
        }
        "indexes" => {
            let pairs = [(p.first.clone(), p.second.clone()) for p in r.pairs]
            g.set_indexes(capillary.IndexOptions { without: r.without.clone(), pairs })?
            done()
        }
        "save_json" => { g.save_json(r.path)?; done() }
        "load_json" => { let n = g.load_json(r.path)?; texts(["${n.nodes}", "${n.links}"]) }
        "load_nodes" => { let n = g.load_nodes(r.path)?; texts(["${n.nodes}"]) }
        "load_links" => { let n = g.load_links(r.path)?; texts(["${n.links}"]) }
        "back_up" => { g.back_up(r.path)?; done() }
        _ => refusal("unknown request")
    }
}

fn reply_to(mut g: capillary.Graph, r: Request) -> Reply
    needs { std.sys.Fs, std.sys.Clock, std.tasks.Tasks }
    fails { capillary.Error }
{
    try { answer(mut g, r)? } catch {
        capillary.TextError { why, .. } => refusal(why.clone())
        capillary.LoadError { line: at, cause, .. } => refusal("line $at: ${std.text.show(cause)}")
        e => refusal(std.text.show(e))
    }
}

/// The next request, or one that asks to stop at the end of the input.
fn next(mut rest: std.bytes.Bytes) -> Option<Request> needs { std.sys.Stdio } {
    let text = std.bytes.Bytes.new()
    let more = line(mut text, mut rest) ?? false
    if !more { return .None }
    let s = text.to_str() ?? ""
    let read: Option<Request> = try {
        let r: Request = std.json.decode(s)?
        .Some(move r)
    } catch { _ => .None }
    read
}

fn tell(move reply: Reply) needs { std.sys.Stdio } { let _ = (try say(move reply)).is_ok() }

/// Answers requests inside of a transaction, until it's told to commit or to roll back.
fn inside(mut g: capillary.Graph, mut rest: std.bytes.Bytes)
    needs { std.sys.Fs, std.sys.Clock, std.sys.Stdio, std.tasks.Tasks }
    fails { Undo, capillary.Error }
{
    tell(done())
    while true {
        let r = match next(mut rest) { .Some(r) => move r, .None => fail Undo {} }
        if r.op == "commit" { return }
        if r.op == "rollback" { fail Undo {} }
        tell(reply_to(mut g, r)?)
    }
}

fn run(mut g: capillary.Graph)
    needs { std.sys.Fs, std.sys.Clock, std.sys.Stdio, std.tasks.Tasks }
    fails { capillary.Error }
{
    let rest = std.bytes.Bytes.new()
    while true {
        let r = match next(mut rest) { .Some(r) => move r, .None => return }
        if r.op == "begin" {
            try { g.transaction() { mut t => inside(mut t, mut rest)? }? } catch {
                Undo {} => {}
                e => fail e
            }
            tell(done())
        } else {
            tell(reply_to(mut g, r)?)
        }
    }
}

/// Opens the graph in `dir` and answers requests until the input ends. With `memory`, the files are
/// only in memory.
fn serve(dir: str, mode: str)
    needs { std.sys.Fs, std.sys.Clock, std.sys.Random, std.sys.Stdio, std.tasks.Tasks }
    fails { std.sys.IoError, capillary.Error }
{
    let options = capillary.OpenOptions { wait_for_disk: mode != "no-wait" }
    let opened = try capillary.Graph.open(dir, options)
    match move opened {
        .Ok(g) => {
            defer g.close_quiet()
            say(done())?
            run(mut g)?
        }
        .Err(e) => say(refusal(std.text.show(e)))?
    }
}

fn start()
    needs { std.sys.Env, std.sys.Fs, std.sys.Clock, std.sys.Random, std.sys.Stdio, std.tasks.Tasks }
    fails { std.sys.IoError, capillary.Error }
{
    let args = std.os.args()
    if args[1] == "memory" {
        provide { std.sys.MemFs } { serve(args[0], args[1])? }
    } else {
        serve(args[0], args[1])?
    }
}

fn complain(why: str) needs { std.sys.Stdio } { std.sys.Stdio.eprintln("probe: $why") }

pub fn main() -> u8 {
    provide { std.sys.Host, std.tasks.PoolTasks } {
        try { start()?; 0 } catch {
            std.sys.IoError { kind, .. } => { complain(std.text.show(kind)); 1 }
            capillary.Error.Damaged { what } => { complain("damaged $what"); 1 }
            _ => { complain("the graph failed"); 1 }
        }
    }
}
"""

names = (f"probe{i}" for i in itertools.count())
folder: Path


@cache
def program() -> Path:
    """The Blood program, built against the released capillary."""
    architecture, sha256 = TOOLCHAINS[platform.machine()]
    release = f"https://github.com/anomalyco/blood/releases/download/v{BLOOD}"
    archive = download(f"{release}/blood-{BLOOD}-linux-{architecture}.tar.gz", sha256)
    with tarfile.open(archive) as packed:
        packed.extractall(archive.parent, filter="data")
    package = folder / "package"
    package.mkdir()
    (package / "package.blood").write_text(PACKAGE)
    (package / "package.lock").write_text(LOCK)
    (package / "main.blood").write_text(PROGRAM)
    environment = os.environ | {"BLOOD_PKG_CACHE": str(folder / "cache")}

    def blood(*arguments: object) -> subprocess.CompletedProcess:
        command = [archive.parent / "blood", *arguments]
        return subprocess.run(
            command, cwd=package, env=environment, capture_output=True, text=True, timeout=600
        )

    # GitHub sometimes drops a connection.
    for attempt in range(4):
        fetched = blood("pkg", "fetch")
        if fetched.returncode == 0 or "hash mismatch" in fetched.stderr:
            break
        time.sleep(5 * (attempt + 1))
    assert fetched.returncode == 0, fetched.stdout + fetched.stderr
    built = blood("build", "probe.main", "-o", folder / "capillary-probe")
    assert built.returncode == 0, built.stdout + built.stderr
    return folder / "capillary-probe"


def plain(cell: object) -> object:
    """A cell of an answer as a Python value. Each is tagged, like {"Int": {"0": 5}}."""
    if cell == "Null":
        return None
    [(tag, held)] = cell.items()
    value = held["0"]
    if tag == "List":
        return [plain(item) for item in value]
    return value


class Graph:
    """A process that has one graph open: in a new folder, unless a path is given."""

    def __init__(self, path: Path | None = None, mode: str = "wait"):
        self.path = path or folder / next(names)
        command = [program(), self.path, mode]
        self.process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )
        self.reply()

    def reply(self) -> dict:
        line = self.process.stdout.readline()
        assert line, "the program stopped"
        reply = json.loads(line)
        if reply["error"]:
            raise RuntimeError(reply["error"])
        return reply

    def ask(self, op: str, text: str = "", path: object = "", **more: object) -> dict:
        request = {"op": op, "text": text, "path": str(path)}
        request |= {"params": [], "rules": [], "without": [], "pairs": []} | more
        self.process.stdin.write(json.dumps(request) + "\n")
        self.process.stdin.flush()
        return self.reply()

    def rows(self, text: str, op: str = "read") -> list[list]:
        return [[plain(cell) for cell in row] for row in self.ask(op, text)["table"]["rows"]]

    def write(self, *texts: str) -> "Graph":
        for text in texts:
            self.ask("write", text)
        return self

    def plan(self, text: str) -> str:
        return " ".join(line for [line] in self.rows(f"EXPLAIN {text}"))

    def close(self) -> None:
        self.process.stdin.close()
        assert self.process.wait(timeout=60) == 0

    def kill(self) -> None:
        self.process.kill()
        self.process.wait()


def chain() -> Graph:
    """Nodes 1 to 4, each linked to the next."""
    return Graph().write("CREATE (:N {i: 1})-[:R]->(:N {i: 2})-[:R]->(:N {i: 3})-[:R]->(:N {i: 4})")


@probe
def property_graph():
    g = Graph().write("CREATE (:A {x: 1})-[:R {y: 2}]->(:B)")
    assert g.rows("MATCH (a:A)-[r:R]->(:B) RETURN a.x, r.y") == [[1, 2]]


@probe
def typed_schema():
    g = Graph()
    # A rule can require a name, but says nothing about its type.
    g.ask("rules", rules=[{"kind": "needed", "label": "P", "name": "name"}])
    g.write("CREATE (:P {name: 'Ann'})", "CREATE (:P {name: 5})")
    assert sorted(g.rows("MATCH (p:P) RETURN toString(p.name)")) == [["5"], ["Ann"]]


@probe
def constraints():
    g = Graph()
    once = {"kind": "once", "label": "P", "name": "email"}
    needed = {"kind": "needed", "label": "P", "name": "name"}
    g.ask("rules", rules=[once, needed])
    g.write("CREATE (:P {email: 'a', name: 'Ann'})")
    refused(lambda: g.write("CREATE (:P {email: 'a', name: 'Bo'})"), "ValueTaken")
    refused(lambda: g.write("CREATE (:P {email: 'b'})"), "PropMissing")
    assert g.rows("MATCH (p:P) RETURN count(*)") == [[1]]


@probe
def nested_values():
    g = Graph().write("CREATE (:A {v: [1, 2]})")
    assert g.rows("MATCH (a:A) RETURN a.v") == [[[1, 2]]]
    refused(lambda: g.write("CREATE (:A {v: [[1]]})"), "a list can't hold another list")
    refused(lambda: g.write("CREATE (:A {v: {a: 1}})"), "a property can't be a map")


@probe
def temporal_spatial():
    g = Graph().write("CREATE (:A {d: date('2026-12-31'), m: datetime('2026-12-31T10:00:00Z')})")
    assert g.rows("MATCH (a:A) RETURN a.d.year, a.m.hour") == [[2026, 10]]
    refused(lambda: g.write("CREATE (:A {p: point({x: 1, y: 2})})"), '"point" isn\'t supported')


@probe
def opencypher():
    g = chain()
    query = "MATCH (n:N) WITH n.i AS i WHERE i > 2 RETURN i ORDER BY i DESC"
    assert g.rows(query) == [[4], [3]]
    g.write("MERGE (n:N {i: 5}) ON CREATE SET n.new = true")
    assert g.rows("MATCH (n:N {new: true}) RETURN n.i") == [[5]]
    # Parts of Cypher are missing.
    refused(lambda: g.rows("CALL { MATCH (n) RETURN n } RETURN n"), "CALL isn't supported")
    refused(lambda: g.rows("MATCH (n) WHERE n.i =~ '1' RETURN n"), "regular expressions")


@probe
def variable_length_paths():
    query = "MATCH (:N {i: 1})-[:R*1..3]->(b) RETURN b.i ORDER BY b.i"
    assert chain().rows(query) == [[2], [3], [4]]


@probe
def shortest_paths():
    g = chain()
    query = (
        "MATCH way = shortestPath((a:N {i: 1})-[:R*]->(b:N {i: 4}))"
        " RETURN length(way), [r IN relationships(way) | r.km]"
    )
    assert g.rows(query)[0][0] == 3
    # A long direct road still counts as one step, so there are no weights.
    g.write("MATCH (a:N {i: 1}), (b:N {i: 4}) CREATE (a)-[:R {km: 100}]->(b)")
    assert g.rows(query) == [[1, [100]]]


@probe
def user_functions():
    g = Graph()
    refused(lambda: g.rows("RETURN mine(1)"), 'no function called "mine"')
    refused(lambda: g.rows("CALL mine() YIELD x RETURN x"), "there are no procedures")


@probe
def graph_algorithms():
    g = chain()
    for name in ("pageRank", "connectedComponents", "louvain"):
        refused(lambda n=name: g.rows(f"RETURN {n}()"), "no function called")
        refused(lambda n=name: g.rows(f"CALL algo.{n}()"), "there are no procedures")


@probe
def vector_index():
    g = Graph().write("CREATE (:D {v: [1.0, 0.0]})")
    similarity = "MATCH (d:D) RETURN vector.similarity.cosine(d.v, [1.0, 0.0])"
    refused(lambda: g.rows(similarity), '"vector.similarity.cosine" isn\'t supported')
    refused(lambda: g.write("CREATE VECTOR INDEX FOR (d:D) ON (d.v)"), 'not "VECTOR"')


@probe
def graph_vector_queries():
    g = Graph().write("CREATE (:D {v: [1.0, 0.0]})-[:R]->(:D {v: [0.0, 1.0]})")
    query = "MATCH (a)-[:R]->(b) RETURN vector.similarity.cosine(a.v, b.v)"
    refused(lambda: g.rows(query), '"vector.similarity.cosine" isn\'t supported')


@probe
def full_text_index():
    g = Graph()
    for text in ("one graph among others", "Graph databases store a graph", "cooking"):
        g.write(f"CREATE (:D {{t: '{text}'}})")
    # Text is found as it is written, with no words and no ranking.
    found = g.rows("MATCH (d:D) WHERE d.t CONTAINS 'graph' RETURN d.t")
    assert sorted(found) == [["Graph databases store a graph"], ["one graph among others"]]
    assert g.rows("MATCH (d:D) WHERE d.t CONTAINS 'graphs' RETURN d.t") == []
    refused(lambda: g.write("CREATE FULLTEXT INDEX FOR (d:D) ON (d.t)"), 'not "FULLTEXT"')


@probe
def on_disk():
    # Written by one process, then read by another that starts afterwards.
    first = Graph().write("CREATE (:N {i: 7})")
    first.close()
    assert (first.path / "CURRENT").is_file()
    assert Graph(first.path).rows("MATCH (n:N) RETURN n.i") == [[7]]


@probe
def in_memory():
    # With Blood's file system in memory, no folder appears.
    g = Graph(mode="memory").write("CREATE (:N {i: 1})")
    assert g.rows("MATCH (n:N) RETURN n.i") == [[1]]
    assert not g.path.exists()


@probe
def property_indexes():
    g = Graph().write("UNWIND range(1, 200) AS i CREATE (:I {city: 'c' + (i % 10), age: i})")
    older = "MATCH (p:I) WHERE p.age > 190 RETURN p.age"
    assert 'with the index of "age"' in g.plan(older)
    g.ask("indexes", without=["age"])
    assert 'index of "age"' not in g.plan(older) and len(g.rows(older)) == 10
    g.ask("indexes", pairs=[{"first": "city", "second": "age"}])
    both = "MATCH (p:I) WHERE p.city = 'c3' AND p.age > 100 RETURN p.age"
    assert 'index of "city" and "age"' in g.plan(both)
    assert sorted(g.rows(both)) == [[age] for age in range(103, 200, 10)]


@probe
def branching():
    # Enough data that closing writes it into a table file, which a backup can share.
    g = Graph().write("UNWIND range(1, 5000) AS i CREATE (:N {i: i})")
    g.close()
    g, copy = Graph(g.path), folder / next(names)
    g.ask("back_up", path=copy)
    shared = [t for t in copy.glob("*.sst") if t.stat().st_ino == (g.path / t.name).stat().st_ino]
    assert shared, sorted(file.name for file in copy.iterdir())
    branch = Graph(copy)
    g.write("CREATE (:Main)")
    branch.write("CREATE (:Branch)", "CREATE (:Branch)")
    count = "MATCH (n) WHERE n:Main OR n:Branch RETURN labels(n), count(*)"
    assert g.rows(count) == [[["Main"], 1]]
    assert branch.rows(count) == [[["Branch"], 2]]


@probe
def acid():
    g = Graph()
    count = "MATCH (n:T) RETURN count(*)"
    for end, expected in (("rollback", 0), ("commit", 2)):
        g.ask("begin")
        g.write("CREATE (:T)", "CREATE (:T)")
        g.ask(end)
        assert g.rows(count) == [[expected]]
    # A program killed in the middle leaves nothing of the transaction, and all that was committed.
    g.ask("begin")
    g.write("CREATE (:T)")
    g.kill()
    assert Graph(g.path).rows(count) == [[2]]


@probe
def concurrent_writers():
    first = Graph()
    refused(lambda: Graph(first.path), "Locked")
    first.write("CREATE (:W)")
    first.close()
    Graph(first.path).write("CREATE (:W)")


@probe
def durability_settings():
    # A change is killed with the program only when it didn't wait for the disk.
    for mode, kept in (("wait", 1), ("no-wait", 0)):
        g = Graph(mode=mode).write("CREATE (:K)")
        g.kill()
        assert Graph(g.path).rows("MATCH (k:K) RETURN count(*)") == [[kept]], mode


@probe
def embedded():
    # The database's files are open in the program that asks, which has no other process.
    g = Graph().write("CREATE (:N {i: 42})")
    pid = g.process.pid
    opened = {os.readlink(link) for link in Path(f"/proc/{pid}/fd").iterdir()}
    assert str(g.path / "LOCK") in opened, opened
    assert not Path(f"/proc/{pid}/task/{pid}/children").read_text().strip()


@probe
def server():
    # An open graph is reachable through no socket.
    g = Graph().write("CREATE (:N)")
    descriptors = Path(f"/proc/{g.process.pid}/fd").iterdir()
    assert not [link for link in descriptors if os.readlink(link).startswith("socket:")]


@probe
def online_backup():
    g = Graph().write("CREATE (:N {i: 1})")
    copy = folder / next(names)
    g.ask("back_up", path=copy)
    # The graph was never closed, and goes on taking writes.
    g.write("CREATE (:N {i: 2})")
    assert Graph(copy).rows("MATCH (n:N) RETURN n.i") == [[1]]
    assert sorted(g.rows("MATCH (n:N) RETURN n.i")) == [[1], [2]]


@probe
def bulk_import():
    nodes, links = folder / "nodes.csv", folder / "links.csv"
    nodes.write_text("id,labels,name,age:int\nann,P,Ann,41\nbo,P,Bo,35\n")
    links.write_text("from,kind,to,since:int\nann,knows,bo,2019\n")
    g = Graph()
    assert g.ask("load_nodes", path=nodes)["texts"] == ["2"]
    assert g.ask("load_links", path=links)["texts"] == ["1"]
    query = "MATCH (a:P)-[k:knows]->(b:P) RETURN a.name, a.age, k.since, b.name"
    assert g.rows(query) == [["Ann", 41, 2019, "Bo"]]


@probe
def export():
    g = Graph().write("CREATE (:P {name: 'Ann'})-[:knows {since: 2019}]->(:P {name: 'Bo'})")
    saved = folder / "saved.jsonl"
    g.ask("save_json", path=saved)
    lines = [json.loads(line) for line in saved.read_text().splitlines()]
    assert [line.get("props") for line in lines] == [
        {"name": "Ann"},
        {"name": "Bo"},
        {"since": 2019},
    ]
    other = Graph()
    assert other.ask("load_json", path=saved)["texts"] == ["2", "1"]
    query = "MATCH (a)-[k:knows]->(b) RETURN a.name, k.since, b.name"
    assert other.rows(query) == [["Ann", 2019, "Bo"]]


@probe
def query_plans():
    g = chain()
    assert 'index of "i"' in g.plan("MATCH (n:N) WHERE n.i > 2 RETURN n.i")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary)
        main("capillary", VERSION)
