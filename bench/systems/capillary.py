# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""capillary, a library for the Blood language. Python talks over a pipe to a small Blood program,
which is built here from the released source."""

import hashlib
import json
import os
import platform
import re
import subprocess
import tarfile
import threading
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from bench.pokec import CYPHER, PROOFS
from bench.system import CypherClient, System, folder_size, numbers, run

VERSION = "0.2.0"
BLOOD = "0.0.25"
TOOLCHAINS = {  # the compiler, by processor
    "x86_64": ("x86_64", "0c5e90877eda2a174500dbe02f37b35b0c5e771a7e60919b3eb42cb517fd7e84"),
    "aarch64": ("arm64", "68a0dd09f4386ee8a39c4120857e015fc94afa1830ca98341bb7a0fb294b2249"),
}
RIGHTS = "[.Clock, .Fs, .Random, .Scheduler]"
PACKAGE = f"""Package {{
    name: "bridge"
    entry: "bridge.main"
    deps: [Dep {{ name: "capillary", source: .Git {{ url: \
"https://github.com/MiraBuildsAI/capillary.git", tag: "v{VERSION}" }}, caps: {RIGHTS} }}]
    grants: [Grant {{ via: ["capillary", "kv"], caps: [.Fs] }}]
}}
"""
# The commits and contents that the build has to use.
LOCK = f"""Lock {{
  deps: [
    LockedDep {{
      name: "capillary"
      url: "https://github.com/MiraBuildsAI/capillary.git"
      version: "{VERSION}"
      ref: "refs/tags/v{VERSION}"
      commit: "1141ffaaf9e434cb96fe58a3e076009872efe549"
      hash: "blake3:2ad40be33153668c5967ec6d577bdf9c9c8e09e846418a3c3e4dbe6b36984b67"
      deps: ["csv", "kv"]
      caps: {RIGHTS}
    }}
    LockedDep {{
      name: "csv"
      url: "https://github.com/anomalyco/blood.git"
      version: "0.1.0"
      ref: "refs/tags/v{BLOOD}"
      commit: "427981f4d5a53da52eaa1f70b75170bd23c2de46"
      hash: "blake3:559662065be04fd56d916ddb8290bda9bd4820d7a2da4c6f4e2ba7c35fb49d65"
      path: "pkg/csv"
    }}
    LockedDep {{
      name: "kv"
      url: "https://github.com/anomalyco/blood.git"
      version: "0.1.0"
      ref: "refs/tags/v{BLOOD}"
      commit: "427981f4d5a53da52eaa1f70b75170bd23c2de46"
      hash: "blake3:dedd98c6fabe3ceabe14b6c2ca57e55202c6ffeabf9b3885c8b6a5f0acbc798a"
      path: "pkg/kv"
      caps: [.Fs]
    }}
  ]
}}
"""
# One request and one reply per line. An error is a text instead of a list of rows.
BRIDGE = r"""namespace bridge

@derive(std.Json)
priv struct Request { priv do: str, priv text: str, priv params: Vec<capillary.Param> }

priv fn answer(mut g: capillary.Graph, line: [u8]) -> str needs { std.sys.Fs, std.sys.Clock, std.tasks.Tasks } {
    try {
        let r: Request = std.json.decode(line.to_str()?)?
        if r.do == "read" { return std.json.encode(g.read(r.text, r.params)?.rows) }
        if r.do == "read more" {
            let limits = capillary.Options { max_bytes: std.u64.MAX }
            return std.json.encode(g.read(r.text, r.params, limits)?.rows)
        }
        if r.do == "write" { return std.json.encode(g.write(r.text, r.params)?.answer.rows) }
        if r.do == "nodes" { let _ = g.load_nodes(r.text)?; return "[]" }
        if r.do == "links" { let _ = g.load_links(r.text)?; return "[]" }
        std.json.encode("no such request")
    } catch {
        capillary.TextError { why, .. } => std.json.encode(why)
        capillary.LoadError { line, cause, .. } => std.json.encode("line $line: ${std.text.show(cause)}")
        std.json.Bad { expected, .. } => std.json.encode("expected $expected")
        std.Malformed { .. } => std.json.encode("this is not UTF-8")
        e => std.json.encode(std.text.show(e))
    }
}

priv fn serve(folder: str) needs { std.sys.Fs, std.sys.Random, std.sys.Clock, std.sys.Stdio, std.tasks.Tasks } fails { capillary.Error, std.sys.IoError } {
    let g = capillary.Graph.open(folder)?
    defer g.close_quiet()
    let waiting = std.bytes.Bytes.new()
    loop {
        let old = waiting.len()
        if std.sys.Stdio.read_in(mut waiting)? == 0 { return }
        let start: u64 = 0
        for i in old..waiting.len() {
            if waiting.byte(i) == '\n' {
                let reply = answer(mut g, waiting.view_of()[start..i])
                std.sys.Stdio.write_out("$reply\n")?
                start = i + 1
            }
        }
        waiting.consume(start)
    }
}

pub fn main() -> u8 {
    provide { std.sys.Host, std.tasks.PoolTasks } {
        try { serve(std.os.args()[0])?; 0 } catch {
            std.sys.IoError { path, .. } => { std.sys.Stdio.eprintln("input or output failed $path"); 1 }
            e => { std.sys.Stdio.eprintln(std.text.show(e)); 1 }
        }
    }
}
"""  # noqa: E501
# The volume of the package cache is the only folder that the next container still has.
KEPT = Path.home() / ".cache" / "uv"


PACKAGES = ["apt-get", "install", "-qq", "--no-install-recommends", "clang", "lld", "git"]


def patiently(*commands: list, **options) -> None:
    """Runs commands that download, again if a connection was dropped."""
    for attempt in range(5):
        try:
            for command in commands:
                run(*command, **options)
            return
        except RuntimeError:
            if attempt == 4:
                raise
            time.sleep(5)


def toolchain(folder: Path) -> Path:
    name, sha256 = TOOLCHAINS[platform.machine()]
    release = f"https://github.com/anomalyco/blood/releases/download/v{BLOOD}"
    with urllib.request.urlopen(f"{release}/blood-{BLOOD}-linux-{name}.tar.gz", timeout=300) as url:
        data = url.read()
    assert hashlib.sha256(data).hexdigest() == sha256, "unexpected content of the Blood compiler"
    (folder / "blood.tar.gz").write_bytes(data)
    with tarfile.open(folder / "blood.tar.gz") as packed:
        packed.extractall(folder / "blood", filter="data")
    return next((folder / "blood").rglob("blood"))


def bridge(folder: Path) -> Path:
    """The program, built once for each version of what it is made of."""
    recipe = hashlib.sha256((PACKAGE + LOCK + BRIDGE + platform.machine()).encode()).hexdigest()
    built = KEPT / f"capillary-{recipe[:16]}"
    if built.exists():
        return built
    patiently(["apt-get", "update", "-qq"], PACKAGES)
    source = folder / "bridge"
    source.mkdir()
    for name, content in (
        ("package.blood", PACKAGE),
        ("package.lock", LOCK),
        ("main.blood", BRIDGE),
    ):
        (source / name).write_text(content)
    blood = toolchain(folder)
    patiently([blood, "pkg", "fetch"], cwd=source)
    run(blood, "build", "bridge.main", "-o", source / "program", cwd=source)
    KEPT.mkdir(parents=True, exist_ok=True)
    new = built.with_suffix(f".{os.getpid()}")
    new.write_bytes((source / "program").read_bytes())
    new.chmod(0o755)
    return new.rename(built)


def cell(value) -> dict:
    """A value the way that capillary writes its own as JSON."""
    if isinstance(value, dict):
        found = [{"name": name, "value": cell(part)} for name, part in value.items()]
        return {"Map": {"0": found}}
    if isinstance(value, list):
        return {"List": {"0": [cell(part) for part in value]}}
    return {"Int" if isinstance(value, int) else "Text": {"0": value}}


def value(cell) -> object:
    """The other way round."""
    if cell == "Null":
        return None
    [found] = cell.values()
    return [value(part) for part in found["0"]] if "List" in cell else found["0"]


class Program:
    """The process that has the graph open. Only one process can have it open."""

    def __init__(self, program: Path, folder: Path):
        self.process = subprocess.Popen(
            [program, folder], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )
        self.lock = threading.Lock()

    def ask(self, do: str, text: str, **parameters) -> list[list]:
        params = [{"name": name, "value": cell(value)} for name, value in parameters.items()]
        line = json.dumps({"do": do, "text": text, "params": params}) + "\n"
        with self.lock:
            self.process.stdin.write(line)
            self.process.stdin.flush()
            reply = self.process.stdout.readline()
        if not reply:
            raise RuntimeError(f"the program ended with code {self.process.wait()}")
        rows = json.loads(reply)
        if isinstance(rows, str):
            raise RuntimeError(rows)
        return [[value(part) for part in row] for row in rows]

    def stop(self) -> None:
        self.process.stdin.close()
        self.process.wait(timeout=60)


def named(row: dict) -> dict:
    return row | {"id": str(row["id"]), "friend": str(row["friend"])}


class Graph(CypherClient):
    """The id of a node is always a text here, so it is turned into a number to add ids up."""

    TEXT = CypherClient.TEXT | {
        f"steps_{steps}": CypherClient.TEXT[f"steps_{steps}"].replace(
            "sum(b.id)", "sum(toInteger(b.id))"
        )
        for steps in (1, 2, 3)
    }

    POKEC_PROOFS = {
        id: re.sub(r"sum\((\w)\.id\)", r"sum(toInteger(\1.id))", query)
        for id, query in PROOFS.items()
    }

    def __init__(self, program: Program):
        self.program = program

    def rows(self, query, **parameters):
        return self.program.ask("read", query, **parameters)

    def lookup(self, id):
        return super().lookup(str(id))

    def within(self, id, steps):
        return super().within(str(id), steps)

    def distance(self, source, target):
        return super().distance(str(source), str(target))

    def pokec(self, id, given):
        query = self.POKEC.get(id, CYPHER[id])
        given = {name: str(value) for name, value in given.items()}
        return numbers(self.program.ask("write" if id in PROOFS else "read more", query, **given))

    def write_one(self, row):
        self.program.ask("write", self.TEXT["write_single"], row=named(row))

    def write_many(self, rows):
        self.program.ask("write", self.TEXT["write_batch"], rows=[named(row) for row in rows])


class Capillary(System):
    name = "capillary"
    version = "0.2.0"
    kind = "embedded"
    client = "Blood library, called from Python over a pipe, queries in Cypher"
    loader = "Graph.load_nodes() and Graph.load_links() from CSV files"
    defaults = "Every commit reaches the disk before it is confirmed."
    sync = "default"
    synced = "This is the default: wait_for_disk is on."
    note = (
        "The library is only for the Blood language, so each request also crosses a pipe from "
        "Python to a small Blood program, as JSON. Requests take turns there. "
        "People are found by the id that every node has, which is always a text. "
        "Reads use one processor, as the library does by default, and loading uses several. "
        "A question about Pokec may use more memory than the default of 1 GB."
    )

    def convert(self, people, knows, folder):
        self.program = bridge(folder)
        with people.open() as source, (folder / "nodes.csv").open("w") as target:
            next(source)
            target.write("id,labels,name,age:int,city\n")
            for line in source:
                id, rest = line.split(",", 1)
                target.write(f"{id},Person,{rest}")
        with knows.open() as source, (folder / "links.csv").open("w") as target:
            next(source)
            target.write("from,kind,to,since:int\n")
            for line in source:
                first, rest = line.split(",", 1)
                target.write(f"{first},KNOWS,{rest}")
        return folder / "nodes.csv", folder / "links.csv"

    @contextmanager
    def running(self, folder, synced):
        self.folder = folder
        self.main = Program(self.program, folder / "people")
        try:
            yield
        finally:
            self.main.stop()

    def load(self, people, knows):
        self.main.ask("nodes", str(people))
        self.main.ask("links", str(knows))

    def connect(self):
        return Graph(self.main)

    def disk(self):
        return folder_size(self.folder)


SYSTEM = Capillary
