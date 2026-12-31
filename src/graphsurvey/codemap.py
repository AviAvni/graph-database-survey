"""The files of a system's own code, for the maps that the pages draw with map.js."""

import csv
import json
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

from . import code
from .models import CodeRules

# "commits" are those of the last 90 days that changed the file, without merges.
FIELDS = ("path", "language", "lines", "comments", "branches", "commits")


def own_files(
    files: list[code.SourceFile], rules: CodeRules, commits: Mapping[str, int]
) -> list[dict]:
    return [
        {
            "path": file.path,
            "language": file.language,
            "lines": file.lines,
            "comments": file.comments,
            "branches": file.branches,
            "commits": commits.get(file.path, 0),
        }
        for file in sorted(files)
        if file.lines and code.categorize(file.path, rules, file.generated) == "product"
    ]


def write(path: Path, files: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(files)


def read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="") as stream:
        return [
            {key: value if key in FIELDS[:2] else int(value) for key, value in row.items()}
            for row in csv.DictReader(stream)
        ]


def numbers(files: list[dict]) -> dict | None:
    """What the pages say in words and tables about a system's files."""
    if not files:
        return None
    total = {key: sum(file[key] for file in files) for key in FIELDS[2:]}
    return {
        "lines": total["lines"],
        "files": len(files),
        "folders": len({file["path"].rpartition("/")[0] for file in files}),
        "per_file": total["lines"] / len(files),
        "comments": total["comments"] / (total["lines"] + total["comments"]),
        "branches": total["branches"] / total["lines"] * 100,
        "changed": sum(file["commits"] > 0 for file in files) / len(files),
        "longest": sorted(files, key=lambda f: (-f["lines"], f["path"]))[:5],
        "busiest": sorted(
            (file for file in files if file["commits"]), key=lambda f: (-f["commits"], f["path"])
        )[:5],
    }


def script(id: str, name: str, repo: str, commit: str, files: list[dict]) -> str:
    """The files inside their folders, as a script, because a page opened from disk cannot fetch.

    A folder is [name, what is in it]. A file is [name, language, lines, comments, branches,
    commits], with the language as its place in the list of languages.
    """
    counted = Counter()
    for file in files:
        counted[file["language"]] += file["lines"]
    languages = [language for language, _ in counted.most_common()]
    top: dict = {}
    for file in files:
        *folders, last = file["path"].split("/")
        here = top
        for folder in folders:
            here = here.setdefault(folder, {})
        here[last] = [languages.index(file["language"]), *(file[key] for key in FIELDS[2:])]

    def packed(folder: dict) -> list:
        return [
            [each, packed(inside)] if isinstance(inside, dict) else [each, *inside]
            for each, inside in folder.items()
        ]

    known = {
        "name": name,
        "repo": repo,
        "commit": commit,
        "languages": languages,
        "files": packed(top),
    }
    text = json.dumps(known, ensure_ascii=False, separators=(",", ":"))
    return f"(globalThis.codeMaps ??= {{}})[{json.dumps(id)}] = {text};\n"
