"""Checks every data file and reports the problems in all of them together.

Feature values are only checked once a file's structure is valid, so fixing a structural
problem can reveal a wrong value in the same file.
"""

from pathlib import Path

import yaml
from pydantic import BaseModel, ValidationError

from .loader import load_yaml
from .models import Checklist, Feature, FeatureEntry, System, Works

SUPPORT_VALUES = ("yes", "partial", "paid", "no", "unknown")


def _load[M: BaseModel](path: Path, root: Path, model: type[M], problems: list[str]) -> M | None:
    where = path.relative_to(root)
    try:
        return model.model_validate(load_yaml(path))
    except FileNotFoundError:
        problems.append(f"{where}: file is missing")
    except yaml.YAMLError as error:
        problems.append(f"{where}: {' '.join(str(error).split())}")
    except ValidationError as error:
        for issue in error.errors():
            field = ".".join(str(part) for part in issue["loc"]) or "file"
            problems.append(f"{where}: {field}: {issue['msg'].removeprefix('Value error, ')}")
    return None


def _value_problem(feature: Feature, entry: FeatureEntry) -> str | None:
    value = entry.value
    if value == "unknown":
        return None
    if feature.kind == "list":
        return None if isinstance(value, list) else "value must be a list or 'unknown'"
    allowed = SUPPORT_VALUES if feature.kind == "support" else (*feature.options, "unknown")
    if value not in allowed:
        return f"value {value!r} is not one of: {', '.join(allowed)}"
    return None


def load_survey(root: Path) -> tuple[Checklist | None, list[System], list[str]]:
    problems: list[str] = []
    checklist = _load(root / "features.yaml", root, Checklist, problems)

    paths = sorted((root / "systems").glob("*"))
    if not paths:
        problems.append("systems: no system files found")

    systems: list[System] = []
    repos: dict[str, str] = {}
    for path in paths:
        where = path.relative_to(root)
        if path.suffix != ".yaml":
            problems.append(f"{where}: unexpected file, system files end in .yaml")
            continue
        system = _load(path, root, System, problems)
        if system is None:
            continue
        systems.append(system)
        if system.id != path.stem:
            problems.append(f"{where}: id: '{system.id}' does not match the file name")
        first = repos.setdefault(system.repo.lower(), path.name)
        if first != path.name:
            problems.append(f"{where}: repo: '{system.repo}' is already used by {first}")
        if checklist is None:
            continue
        for feature_id, entry in system.features.items():
            feature = checklist.features.get(feature_id)
            problem = _value_problem(feature, entry) if feature else "not in features.yaml"
            if problem:
                problems.append(f"{where}: features.{feature_id}: {problem}")
    known = {system.id: i for i, system in enumerate(systems)}
    for path in sorted((root / "works").glob("*")):
        if path.stem not in known or path.suffix != ".yaml":
            problems.append(f"{path.relative_to(root)}: does not belong to a system")
        elif works := _load(path, root, Works, problems):
            place = known[path.stem]
            systems[place] = systems[place].model_copy(update={"works": works})
    return checklist, systems, problems
