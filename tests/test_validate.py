import shutil
from datetime import date, timedelta
from pathlib import Path

import pytest

from graphsurvey.loader import load_yaml
from graphsurvey.models import Architecture
from graphsurvey.validate import load_survey

ROOT = Path(__file__).parent.parent

SYSTEM = """\
id: demo
name: Demo
repo: acme/demo
run_modes:
  value: [embedded]
  checked: 2026-12-01
  evidence: https://example.org/run
query_languages:
  value: [Cypher]
  checked: 2026-12-01
  evidence: https://example.org/query
license:
  spdx: MIT
  osi_approved: true
  file: LICENSE
  reviewed_blob: 0123456789abcdef0123456789abcdef01234567
  checked: 2026-12-01
version_source:
  type: tag
  pattern: '^v(?P<version>\\d+\\.\\d+\\.\\d+)$'
features:
  acid:
    value: yes
    checked: 2026-12-01
    version: "1.2.3"
    evidence: https://example.org/acid
    quote: Transactions are fully ACID.
  isolation_level:
    value: snapshot
    checked: 2026-12-01
    version: "1.2.3"
    evidence: https://example.org/isolation
    quote: Text copied from the page.
  client_languages:
    value: [Python, Rust]
    checked: 2026-12-01
    version: "1.2.3"
    evidence: https://example.org/clients
    quote: Text copied from the page.
  sharding:
    value: unknown
    checked: 2026-12-01
    note: Searched the documentation for sharding and partitioning.
"""


@pytest.fixture
def survey(tmp_path):
    shutil.copy(ROOT / "features.yaml", tmp_path)
    (tmp_path / "systems").mkdir()

    def write(text: str = SYSTEM, name: str = "demo.yaml") -> list[str]:
        (tmp_path / "systems" / name).write_text(text)
        return load_survey(tmp_path)[2]

    return write


def test_repository_data_is_valid():
    checklist, systems, problems = load_survey(ROOT)
    assert problems == []
    assert systems and checklist.features


def test_maintainer_affiliation_is_disclosed():
    _, systems, _ = load_survey(ROOT)
    assert next(s for s in systems if s.id == "falkordb").affiliation


def test_valid_system_passes(survey):
    assert survey() == []


TOMORROW_PLUS = str(date.today() + timedelta(days=3))


def test_an_extension_runs_the_way_its_host_does(survey):
    entry = (
        "  server:\n    value: yes\n    checked: 2026-12-01\n"
        '    version: "1"\n    evidence: https://example.org/x\n    quote: Copied text\n  acid:'
    )
    text = SYSTEM.replace("  acid:", entry, 1)
    assert any("run_modes disagrees" in problem for problem in survey(text))
    text = text.replace("value: [embedded]", "value: [extension]", 1)
    text = text.replace("query_languages:", "extends: PostgreSQL\n\nquery_languages:", 1)
    assert survey(text) == []


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        ("name: Demo\n", "", "name: Field required"),
        ("name: Demo", "name: Demo\ncolour: red", "colour: Extra inputs are not permitted"),
        ("name: Demo", "name: Demo\nname: Other", "duplicate key 'name'"),
        ("id: demo", "id: other", "does not match the file name"),
        ("repo: acme/demo", "repo: https://github.com/acme/demo", "repo: "),
        ("value: [embedded]", "value: [cloud]", "run_modes.value.0"),
        ("value: [embedded]", "value: [extension]", "'extends' must name the host database"),
        ("(?P<version>", "(", "needs a (?P<version>...) group"),
        ("pattern: '^v", "pattern: 'v", "must start with ^"),
        ("type: tag", "type: commit", "'pattern' is not used"),
        ("type: tag", "type: file", "type 'file' needs 'repo' and 'path'"),
        ("type: tag", "type: tag\n  path: a.yml\n  repo: a/b", "other types do not use them"),
        ("  acid:", "  time_machine:", "features.time_machine: not in features.yaml"),
        ("value: yes", "value: maybe", "value 'maybe' is not one of"),
        ("value: yes", "value: true", "features.acid.value"),
        ("value: yes", "value: no", "value 'no' needs a note"),
        ("value: yes", "value: partial", "value 'partial' needs a note"),
        ("value: snapshot", "value: yes", "value 'yes' is not one of"),
        ("value: [Python, Rust]", "value: yes", "value must be a list"),
        ("    evidence: https://example.org/acid\n", "", "features.acid: missing evidence"),
        ("    quote: Transactions are fully ACID.\n", "", "features.acid: missing quote"),
        ("quote: Transactions are fully ACID.", "quote: ACID", "features.acid.quote"),
        ("https://example.org/acid", "see the docs", "features.acid.evidence"),
        ('version: "1.2.3"', "version: 1.10", "features.acid.version"),
        ("checked: 2026-12-01", f"checked: {TOMORROW_PLUS}", "is in the future"),
        ("    note: Searched the documentation for sharding and partitioning.\n", "",
         "'unknown' needs a note"),
        ("  acid:", "  embedded:\n    value: no\n    checked: 2026-12-01\n"
         '    version: "1"\n    evidence: https://example.org/x\n    quote: Copied text\n'
         "    note: x\n  acid:",
         "run_modes disagrees"),
        ("id: demo", "id: [demo", "demo.yaml: "),
    ],
)  # fmt: skip
def test_broken_system_is_rejected(survey, old, new, expected):
    assert old in SYSTEM
    problems = survey(SYSTEM.replace(old, new, 1))
    assert any(expected in problem for problem in problems), problems


def test_two_systems_cannot_share_a_repository(survey):
    survey()
    problems = survey(SYSTEM.replace("id: demo", "id: copy"), "copy.yaml")
    assert any("already used by" in problem for problem in problems), problems


def test_wrong_file_extension_is_rejected(survey):
    survey()
    assert any("end in .yaml" in problem for problem in survey(SYSTEM, "extra.yml"))


def test_missing_checklist_is_reported(tmp_path):
    problems = load_survey(tmp_path)[2]
    assert "features.yaml: file is missing" in problems
    assert "systems: no system files found" in problems


def test_repeated_feature_id_is_rejected(survey, tmp_path):
    path = tmp_path / "features.yaml"
    path.write_text(path.read_text().replace("- id: rdf", "- id: property_graph"))
    assert any("repeated feature id: property_graph" in problem for problem in survey())


def test_yes_and_no_stay_text(tmp_path):
    path = tmp_path / "values.yaml"
    path.write_text("a: yes\nb: no\nc: true\nd: 2026-12-01\n")
    assert load_yaml(path) == {"a": "yes", "b": "no", "c": True, "d": date(2026, 12, 1)}


def test_an_architecture_answer_is_one_short_phrase():
    entry = {"value": "x" * 81, "checked": "2026-12-28", "version": "1"}
    entry |= {"evidence": "https://example.org", "quote": "long enough"}
    with pytest.raises(ValueError, match="one phrase"):
        Architecture.model_validate({"storage": entry})
