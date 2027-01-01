"""The shape of the survey's data files."""

import re
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal
from urllib.parse import quote

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)


def _not_in_future(value: date) -> date:
    # One day of slack: contributors ahead of UTC may already be on tomorrow's date.
    if value > datetime.now(UTC).date() + timedelta(days=1):
        raise ValueError(f"date {value} is in the future")
    return value


Id = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*$")]
Text = Annotated[str, StringConstraints(min_length=1, strip_whitespace=True)]
Repo = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")]
Url = Annotated[str, StringConstraints(pattern=r"^https://[^\s/]+\.[^\s]+$")]
Checked = Annotated[date, AfterValidator(_not_in_future)]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --- features.yaml ---


class Feature(Model):
    id: Id
    name: Text
    kind: Literal["support", "choice", "list"] = "support"
    definition: Text
    partial: Text | None = None
    options: list[Id] | None = None

    @model_validator(mode="after")
    def _options_match_kind(self) -> "Feature":
        if (self.kind == "choice") != bool(self.options):
            raise ValueError("'options' is required for kind 'choice' and not allowed otherwise")
        if self.partial and self.kind != "support":
            raise ValueError("'partial' only applies to kind 'support'")
        return self


class FeatureGroup(Model):
    id: Id
    name: Text
    features: list[Feature] = Field(min_length=1)


class Checklist(Model):
    groups: list[FeatureGroup] = Field(min_length=1)

    @model_validator(mode="after")
    def _ids_are_unique(self) -> "Checklist":
        for label, ids in (
            ("group", [g.id for g in self.groups]),
            ("feature", [f.id for g in self.groups for f in g.features]),
        ):
            repeated = sorted({i for i in ids if ids.count(i) > 1})
            if repeated:
                raise ValueError(f"repeated {label} id: {', '.join(repeated)}")
        return self

    @property
    def features(self) -> dict[str, Feature]:
        return {f.id: f for g in self.groups for f in g.features}


# --- systems/*.yaml ---


class RunModes(Model):
    value: list[Literal["embedded", "server", "extension"]] = Field(min_length=1)
    checked: Checked
    evidence: Url


class QueryLanguages(Model):
    value: list[Text] = Field(min_length=1)
    checked: Checked
    evidence: Url


class License(Model):
    spdx: Text
    osi_approved: bool
    file: Text
    # Git id of the licence file that was reviewed, so any later change to it can be noticed.
    reviewed_blob: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
    checked: Checked
    note: Text | None = None


class CodeRules(Model):
    """Corrections to the default sorting of source files. See docs/DATA.md."""

    product: list[Text] = []
    vendored: list[Text] = []
    generated: list[Text] = []
    support: list[Text] = []
    # For file name patterns whose ending belongs to several languages, such as *.pl.
    languages: dict[Text, Text] = {}
    note: Text | None = None


class History(Model):
    """For repositories whose commits include work on another project. See docs/DATA.md."""

    own_commits_from: date | None = None
    note: Text | None = None

    @model_validator(mode="after")
    def _explained(self):
        if self.own_commits_from and not self.note:
            raise ValueError("own_commits_from needs a note that says whose commits came before")
        return self


class VersionSource(Model):
    """Where the current version comes from. See docs/DATA.md."""

    type: Literal["tag", "file", "commit"]
    pattern: Text | None = None
    repo: Repo | None = None
    path: Text | None = None

    @model_validator(mode="after")
    def _pattern_is_usable(self) -> "VersionSource":
        if (self.type == "file") != bool(self.repo and self.path):
            raise ValueError("type 'file' needs 'repo' and 'path', and other types do not use them")
        if self.type == "commit":
            if self.pattern:
                raise ValueError("'pattern' is not used when type is 'commit'")
            return self
        if not self.pattern:
            raise ValueError(f"'pattern' is required when type is '{self.type}'")
        try:
            compiled = re.compile(self.pattern)
        except re.error as error:
            raise ValueError(f"'pattern' is not a valid regular expression: {error}") from error
        if "version" not in compiled.groupindex:
            raise ValueError("'pattern' needs a (?P<version>...) group")
        if not (self.pattern.startswith("^") and self.pattern.endswith("$")):
            raise ValueError("'pattern' must start with ^ and end with $")
        return self


class FeatureEntry(Model):
    # Checked against the feature's kind in validate.py, which has the checklist.
    value: str | list[Text]
    checked: Checked
    version: Text | None = None
    evidence: Url | None = None
    quote: Annotated[str, StringConstraints(min_length=8, max_length=250)] | None = None
    confirmed_by_run: bool = False
    note: Text | None = None

    @model_validator(mode="after")
    def _claims_have_evidence(self) -> "FeatureEntry":
        if self.value == "unknown":
            if not self.note:
                raise ValueError("'unknown' needs a note saying where you looked")
            if self.confirmed_by_run:
                raise ValueError("'unknown' cannot be confirmed by a run")
            return self
        missing = [name for name in ("version", "evidence", "quote") if not getattr(self, name)]
        if missing:
            raise ValueError(f"missing {', '.join(missing)}")
        if self.value in ("partial", "paid", "no", []) and not self.note:
            raise ValueError(f"value {self.value!r} needs a note explaining it")
        return self


class Architecture(Model):
    """Four questions about how a system is built. Each answer is a short phrase."""

    storage: FeatureEntry | None = None
    engine: FeatureEntry | None = None
    writers: FeatureEntry | None = None
    execution: FeatureEntry | None = None

    @model_validator(mode="after")
    def _answers_are_short(self) -> "Architecture":
        for name, entry in self:
            if entry and not (isinstance(entry.value, str) and len(entry.value) <= 80):
                raise ValueError(f"{name}: the answer must be one phrase of at most 80 characters")
        return self


PICTURES = {
    "storing": ("tables", "matrix", "records"),
    "asking": ("plan", "batches"),
    "sharing": ("clients",),
    "saving": ("disk",),
}


class CodeLines(Model):
    """Lines of source code, as they stand in the version that was read."""

    file: Text
    line: int
    text: Annotated[str, StringConstraints(min_length=4)]
    # Only for code of another project that is part of the system.
    repo: Repo | None = None
    ref: Text | None = None

    @model_validator(mode="after")
    def _is_code(self) -> "CodeLines":
        if (self.repo is None) != (self.ref is None):
            raise ValueError("'repo' and 'ref' belong together")
        if self.text.lstrip().startswith(("//", "/*", "* ", "///", "# ")):
            raise ValueError(f"{self.file} line {self.line}: a comment is not evidence")
        return self

    def url(self, works: "Works") -> str:
        last = self.line + self.text.rstrip("\n").count("\n")
        end = f"-L{last}" if last > self.line else ""
        place = f"{self.repo or works.repo}/blob/{self.ref or works.ref}/{quote(self.file)}"
        return f"https://github.com/{place}#L{self.line}{end}"


class Step(Model):
    text: Annotated[str, StringConstraints(min_length=1, max_length=260)]
    code: Annotated[list[CodeLines], Field(min_length=1, max_length=3)]
    show: list = []
    after: Text | None = None


class Aside(Model):
    about: Text
    text: Text
    code: Annotated[list[CodeLines], Field(min_length=1, max_length=3)]


class Answer(Model):
    """One question about how a system works: a picture, and steps that each rest on code."""

    title: Annotated[str, StringConstraints(min_length=1, max_length=75)]
    picture: dict
    steps: Annotated[list[Step], Field(min_length=3, max_length=7)]
    note: Aside | None = None

    def drawing(self) -> dict:
        steps = [
            step.model_dump(include={"show", "after"}, exclude_none=True) for step in self.steps
        ]
        return {**self.picture, "steps": steps}


class Works(Model):
    """How a system works, from works/<id>.yaml. The pictures are drawn by templates/works.js."""

    version: Text
    repo: Repo
    ref: Text
    checked: Checked
    storing: Answer
    asking: Answer
    sharing: Answer
    saving: Answer

    @property
    def code(self) -> list[CodeLines]:
        answers = (self.storing, self.asking, self.sharing, self.saving)
        parts = [part for a in answers for part in (*a.steps, *([a.note] if a.note else []))]
        return [item for part in parts for item in part.code]

    @model_validator(mode="after")
    def _has_known_pictures(self) -> "Works":
        for name, kinds in PICTURES.items():
            kind = getattr(self, name).picture.get("kind")
            if kind not in kinds:
                raise ValueError(f"{name}: the picture must be one of: {', '.join(kinds)}")
        return self


class System(Model):
    id: Id
    name: Text
    repo: Repo
    affiliation: Text | None = None
    run_modes: RunModes
    extends: Text | None = None
    query_languages: QueryLanguages
    license: License
    version_source: VersionSource
    code: CodeRules = CodeRules()
    history: History = History()
    architecture: Architecture = Architecture()
    features: dict[Id, FeatureEntry] = {}
    works: Works | None = None  # from works/<id>.yaml

    @property
    def judged(self) -> dict[str, FeatureEntry]:
        """Everything with a source that can go out of date."""
        built = {f"architecture {name}": entry for name, entry in self.architecture if entry}
        return self.features | built

    @model_validator(mode="after")
    def _is_consistent(self) -> "System":
        if ("extension" in self.run_modes.value) != bool(self.extends):
            raise ValueError("'extends' must name the host database for run mode 'extension'")
        if self.extends:
            return self  # an extension runs the way its host does
        for mode in ("embedded", "server"):
            entry = self.features.get(mode)
            if entry and entry.value in ("yes", "no"):
                if (entry.value == "yes") != (mode in self.run_modes.value):
                    raise ValueError(f"feature '{mode}' is {entry.value} but run_modes disagrees")
        return self
