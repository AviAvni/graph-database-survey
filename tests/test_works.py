import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from graphsurvey.models import Works
from graphsurvey.pages import wrong_lines
from graphsurvey.validate import load_survey

ROOT = Path(__file__).parent.parent
EXPLAINED = {system.id: system.works for system in load_survey(ROOT)[1] if system.works}
needs_node = pytest.mark.skipif(not shutil.which("node"), reason="Node is not installed")

# Draws a picture without a browser. Letters are about half as wide as they are high.
CHECK = """
const { readFileSync } = require("node:fs");
eval(readFileSync(process.argv[1], "utf8"));
const { build, WIDTH, HEIGHT } = globalThis.works;
const bad = new Set(), found = [];
for (const [name, picture] of Object.entries(JSON.parse(readFileSync(0, "utf8")))) {
  let steps;
  try { steps = build(picture); } catch (error) { bad.add(`${name}: ${error.message}`); continue; }
  steps.forEach((beats, k) => {
    if (!beats.length) bad.add(`${name} step ${k + 1}: nothing happens`);
    for (const { things } of beats) for (const [id, it] of things) {
      const numbers = [it.x, it.y, it.w, it.h];
      if (!numbers.every(Number.isFinite)) bad.add(`${name} step ${k + 1}: ${id} has no place`);
      const [right, low] = [Math.max(it.x, it.x + it.w), Math.max(it.y, it.y + it.h)];
      const outside = it.x < 0 || it.y < 0 || right > WIDTH || low > HEIGHT;
      if (outside) bad.add(`${name} step ${k + 1}: ${id} is outside`);
      const long = it.kind === "box" && it.text && it.text.length * 5.2 > it.w + 8;
      if (long) bad.add(`${name} step ${k + 1}: "${it.text}" is too long`);
      const raw = /(^|[ ,])[pk][0-4]( |$)|^'.*'$/.test(it.text ?? "");
      if (raw) bad.add(`${name} step ${k + 1}: "${it.text}" shows its colour code or its quotes`);
    }
  });
  found.push([name, steps.map((beats) => beats.left?.[0])]);
}
console.log(JSON.stringify({ bad: [...bad], left: Object.fromEntries(found) }));
"""


def draw(pictures: dict) -> dict:
    command = ["node", "-e", CHECK, str(ROOT / "templates" / "works.js")]
    done = subprocess.run(
        command, input=json.dumps(pictures), capture_output=True, text=True, check=True
    )
    return json.loads(done.stdout)


@needs_node
def test_every_picture_can_be_drawn():
    pictures = {
        f"{id} {key}": getattr(works, key).drawing()
        for id, works in EXPLAINED.items()
        for key in ("storing", "asking", "sharing", "saving")
    }
    assert draw(pictures)["bad"] == []


def disk(files, *steps):
    return {"kind": "disk", "files": files, "steps": [{"show": show} for show in steps]}


@needs_node
def test_a_restart_finds_only_what_was_safe_on_disk():
    data, log = {"name": "Data", "holds": "data"}, {"name": "Log", "holds": "log"}
    left = draw(
        {
            "forced": disk([data, log], ["change", "log"], ["force"], ["apply", "answer"]),
            "never forced": disk([data, log], ["change", "log"], ["apply"], ["answer"]),
            "file": disk([data], ["change", "apply"], ["answer"], ["file"]),
            "nothing on disk": disk([], ["change"], ["apply"], ["answer"]),
        }
    )["left"]
    assert left == {
        "forced": [31, 32, 32],
        "never forced": [31, 31, 31],
        "file": [31, 31, 32],
        "nothing on disk": [None, None, None],
    }


@pytest.mark.parametrize("id", EXPLAINED)
def test_a_story_is_told_to_its_end(id):
    works = EXPLAINED[id]
    acts = {
        key: [
            act
            for step in getattr(works, key).steps
            for turn in step.show
            if isinstance(turn, str)
            for act in turn.split(" + ")
        ]
        for key in ("asking", "sharing", "saving")
    }
    if works.asking.picture["kind"] == "plan":
        rows = works.asking.picture["style"] == "row"
        middle = ["row1", "row2", "row3"] if rows else ["hop1", "hop2", "give"]
        assert acts["asking"] == ["plan", "find", *middle]
        roles = [stage["does"] for stage in works.asking.picture["plan"]]
        assert all(roles.count(role) == 1 for role in ("find", "hop1", "hop2", "give"))
    assert acts["sharing"][0] == "read"
    assert acts["sharing"].count("see") == acts["sharing"].count("end") == 1
    for writer in ("first", "second", "third"):
        ends = [act for act in acts["sharing"] if act in (f"commit {writer}", f"fail {writer}")]
        assert len(ends) == 1, writer
    assert acts["saving"][0] == "change" and "answer" in acts["saving"]


def edited(change):
    data = yaml.safe_load((ROOT / "works/neo4j.yaml").read_text())
    change(data)
    return data


def test_a_comment_is_not_evidence():
    def change(data):
        data["saving"]["steps"][0]["code"][0]["text"] = "// the log is forced to disk"

    with pytest.raises(ValueError, match="a comment is not evidence"):
        Works.model_validate(edited(change))


def test_a_line_that_moved_is_noticed():
    works = Works.model_validate(edited(lambda data: None))
    files = {}
    for item in works.code:
        lines = files.setdefault(f"{item.ref or works.ref}/{item.file}", {})
        for i, text in enumerate(item.text.splitlines()):
            lines[item.line + i] = f"    {lines.get(item.line + i, '')} {text}"

    def read(repo, path, moved=0):
        lines = files[path]
        return "\n" * moved + "\n".join(lines.get(n, "") for n in range(1, max(lines) + 1))

    assert wrong_lines(works, read) == []
    assert len(wrong_lines(works, lambda repo, path: read(repo, path, 1))) == len(works.code)
