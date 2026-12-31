import json
import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest

from graphsurvey import codemap, sources
from graphsurvey.code import SourceFile
from graphsurvey.models import CodeRules

ROOT = Path(__file__).parent.parent
FILES = [
    SourceFile("src/main/engine/plan.rs", "Rust", 600, comments=200, branches=60),
    SourceFile("src/main/engine/run.rs", "Rust", 200),
    SourceFile("src/main/engine/glue.c", "C", 100),
    SourceFile("src/main/store/page.rs", "Rust", 90),
    SourceFile("src/main/lib.rs", "Rust", 10),
    SourceFile("tests/plan.rs", "Rust", 5000),
    SourceFile("src/main/bindings.rs", "Rust", 700, generated=True),
    SourceFile("src/main/empty.rs", "Rust", 0),
]


@pytest.fixture
def own():
    return codemap.own_files(FILES, CodeRules(), {"src/main/lib.rs": 7, "tests/plan.rs": 9})


def test_only_own_code_is_kept(own, tmp_path):
    assert [file["path"].removeprefix("src/main/") for file in own] == [
        "engine/glue.c",
        "engine/plan.rs",
        "engine/run.rs",
        "lib.rs",
        "store/page.rs",
    ]
    codemap.write(tmp_path / "code" / "a.csv", own)
    assert codemap.read(tmp_path / "code" / "a.csv") == own
    assert codemap.read(tmp_path / "code" / "b.csv") == []


def test_numbers(own):
    found = codemap.numbers(own)
    assert (found["lines"], found["files"], found["folders"]) == (1000, 5, 3)
    assert (found["per_file"], found["branches"], found["changed"]) == (200, 6, 0.2)
    assert found["comments"] == pytest.approx(200 / 1200)
    assert found["longest"][0]["path"] == "src/main/engine/plan.rs"
    assert [file["path"] for file in found["busiest"]] == ["src/main/lib.rs"]
    assert codemap.numbers([]) is None


def git(folder, *command, day="2026-06-01"):
    when = {"GIT_AUTHOR_DATE": f"{day}T12:00:00Z", "GIT_COMMITTER_DATE": f"{day}T12:00:00Z"}
    who = ["-c", "user.name=a", "-c", "user.email=a@example.org", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", folder, *who, *command], check=True, env=when | {"PATH": PATH})


PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"


@pytest.fixture
def history(tmp_path):
    """A project with one old commit and, since September, three new ones and a merge."""
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    git(origin, "config", "uploadpack.allowFilter", "true")
    git(origin, "config", "uploadpack.allowAnySHA1InWant", "true")

    def commit(day, **files):
        for name, text in files.items():
            (origin / f"{name}.rs").write_text(text)
        git(origin, "add", ".")
        git(origin, "commit", "-q", "-m", "commit", day=day)

    commit("2026-01-01", old="1", often="1", näme="1")
    commit("2026-09-01", often="2")
    git(origin, "switch", "-q", "-c", "side")
    commit("2026-09-02", näme="2")
    git(origin, "switch", "-q", "main")
    commit("2026-09-03", often="3")
    git(origin, "merge", "-q", "--no-ff", "-m", "merge", "side", day="2026-09-04")
    copy = tmp_path / "copy"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{origin}", copy], check=True)
    return copy


def test_recent_commits_are_counted_for_each_file(history):
    assert sources.commits_by_file(history, date(2026, 8, 1)) == {"often.rs": 2, "näme.rs": 1}


def test_a_project_without_recent_commits_has_none(history):
    assert sources.commits_by_file(history, date(2026, 10, 1)) == {}


# The layout is in map.js, so Node runs it here. CI has it.
CHECK = """
require(process.argv[1]);
const { layout, shadeOf, unpack } = testing;
eval(process.argv[2]);
const top = unpack(codeMaps.a);
const every = (tiles) => tiles.flatMap((tile) => [tile, ...every(tile.inside ?? [])]);
const tiles = every(layout(top, 0, 0, 1200, 700));
console.log(JSON.stringify(tiles.map(({ node, left, top, width, height, inside }) => ({
  name: node.name, path: node.path, lines: node.lines, files: node.files, rest: node.rest,
  shade: shadeOf(node, "length"), box: [left, top, width, height],
  inside: inside?.map((each) => each.node.lines) ?? null,
}))));
"""


def drawn(files):
    text = codemap.script("a", "A", "a/a", "c0", files)
    command = ["node", "-e", CHECK, str(ROOT / "templates" / "map.js"), text]
    done = subprocess.run(command, capture_output=True, text=True, check=True)
    return json.loads(done.stdout)


needs_node = pytest.mark.skipif(not shutil.which("node"), reason="Node is not installed")


@needs_node
def test_folders_are_drawn_with_their_files_inside(own):
    tiles = {tile["path"]: tile for tile in drawn(own)}
    # src holds only main, so the two are drawn as one.
    assert tiles["src/main"]["name"] == "src/main"
    engine = tiles["src/main/engine"]
    assert (engine["lines"], engine["files"], engine["shade"]) == (900, 3, 2)
    assert engine["inside"] == [600, 200, 100]
    assert tiles["src/main/engine/plan.rs"]["shade"] == 3


def many():
    sizes = [((i * 7919) % 900 + 1, f"f{i % 7}/g{i % 13}/{i}.go") for i in range(1500)]
    return codemap.own_files(
        [SourceFile(path, "Go", lines) for lines, path in sizes], CodeRules(), {}
    )


@needs_node
def test_every_line_is_on_the_map_once():
    files = many()
    tiles = drawn(files)
    for tile in tiles:
        if tile["inside"]:
            assert sum(tile["inside"]) == tile["lines"]
    ends = [tile for tile in tiles if tile["inside"] is None]
    assert sum(tile["lines"] for tile in ends) == sum(file["lines"] for file in files)
    assert sum(tile["files"] for tile in ends) == len(files)
    assert any(tile.get("rest") for tile in ends)  # the smallest are drawn together


@needs_node
def test_tiles_stay_inside_the_map_and_do_not_overlap():
    ends = [tile["box"] for tile in drawn(many()) if tile["inside"] is None]
    for x, y, w, h in ends:
        assert x >= 0 and y >= 0 and x + w <= 1200.01 and y + h <= 700.01
    for i, (x, y, w, h) in enumerate(ends):
        for a, b, c, d in ends[i + 1 :]:
            assert x + w <= a + 0.01 or a + c <= x + 0.01 or y + h <= b + 0.01 or b + d <= y + 0.01
