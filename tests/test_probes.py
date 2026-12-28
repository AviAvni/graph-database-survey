"""The probes need the databases, so CI runs them separately. This checks the bookkeeping."""

import ast
import re
import sys
from pathlib import Path

import pytest

from graphsurvey.validate import load_survey

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "probes"))

from select_systems import select  # noqa: E402

SYSTEMS = load_survey(ROOT)[1]


def probes_of(system_id: str) -> tuple[set[str], str | None]:
    """The probed features and the version they run."""
    path = ROOT / "probes" / f"probe_{system_id}.py"
    if not path.exists():
        return set(), None
    text = path.read_text()
    names = {
        node.name
        for node in ast.parse(text).body
        if isinstance(node, ast.FunctionDef)
        and any(isinstance(d, ast.Name) and d.id == "probe" for d in node.decorator_list)
    }
    return names, re.search(r'^VERSION = "(.+)"$', text, re.MULTILINE)[1]


@pytest.mark.parametrize("system", SYSTEMS, ids=lambda system: system.id)
def test_confirmed_entries_have_a_probe(system):
    probes, version = probes_of(system.id)
    confirmed = {name for name, entry in system.features.items() if entry.confirmed_by_run}
    assert confirmed == probes
    assert {system.features[name].version for name in confirmed} <= {version}


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        ([], ["a", "b"]),
        (["probes/common.py"], ["a", "b"]),
        (["systems/a.yaml", "README.md"], ["a"]),
        (["probes/probe_b.py"], ["b"]),
        (["systems/no_probe_yet.yaml"], []),
    ],
)
def test_only_the_systems_that_changed_are_probed(changed, expected):
    assert select(changed, ["a", "b"]) == expected
