import argparse
import json
import os
import sys
from datetime import UTC, date, datetime
from pathlib import Path

from . import editions
from .collect import SOURCES, collect, load_facts
from .pages import Pages, wrong_lines
from .report import build, question_names
from .sources import GitHub
from .stale import find_all, sync_issues
from .validate import load_survey


def _load_or_exit(root: Path):
    checklist, systems, problems = load_survey(root)
    if problems:
        print("\n".join(problems), file=sys.stderr)
        raise SystemExit(f"\n{len(problems)} problem(s) found")
    return checklist, systems


def _github() -> GitHub:
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        raise SystemExit("Set GITHUB_TOKEN first, for example: GITHUB_TOKEN=$(gh auth token)")
    return GitHub(token)


def _validate(args: argparse.Namespace) -> int:
    checklist, systems = _load_or_exit(args.root)
    cells = len(systems) * len(checklist.features)
    filled = sum(len(system.features) for system in systems)
    print(
        f"OK: {len(systems)} systems, {len(checklist.features)} features, "
        f"{filled} of {cells} entries checked"
    )
    return 0


def _collect(args: argparse.Namespace) -> int:
    _, systems = _load_or_exit(args.root)
    if args.only:
        systems = [system for system in systems if system.id in args.only]
    failures = collect(args.root, systems, _github(), args.as_of, tuple(args.source or SOURCES))
    for failure in failures:
        text = "{system}: {source}: {error}".format(**failure)
        print(f"::warning::{text}" if os.environ.get("GITHUB_ACTIONS") else text)
    print(f"Collected {len(systems)} systems as of {args.as_of}, {len(failures)} failure(s)")
    # A few failures are normal and keep old values. A source failing everywhere is not.
    broken = [s for s in SOURCES if sum(f["source"] == s for f in failures) == len(systems)]
    return 1 if broken else 0


def _build(args: argparse.Namespace) -> int:
    checklist, systems = _load_or_exit(args.root)
    missing = build(args.root, checklist, systems, args.out)
    if missing:
        print(f"Left out, no facts collected yet: {', '.join(missing)}", file=sys.stderr)
    print(f"Built {args.out / 'index.html'}")
    return 0


def _edition(args: argparse.Namespace) -> int:
    """Builds the site of an edition, and keeps what later editions are compared with."""
    if not editions.is_id(args.id):
        raise SystemExit("An edition is named after its month, for example 2027-01")
    target = args.root / "data" / "editions" / f"{args.id}.json"
    if target.exists():
        raise SystemExit(f"The edition {args.id} exists already and may not change")
    checklist, systems = _load_or_exit(args.root)
    if missing := build(args.root, checklist, systems, args.out, args.id):
        raise SystemExit(f"No facts collected for {', '.join(missing)}")
    state = args.out / "edition.json"
    earlier = [one for one in editions.load(args.root) if one["id"] < args.id]
    names = question_names(checklist)
    args.notes.write_text(editions.notes(args.id, json.loads(state.read_text()), earlier, names))
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(state.read_bytes())
    print(f"Built the edition {args.id} in {args.out} and kept {target}")
    return 0


def _stale(args: argparse.Namespace) -> int:
    _, systems = _load_or_exit(args.root)
    facts = {system.id: load_facts(args.root, system.id) for system in systems}
    github = _github() if os.environ.get("GITHUB_TOKEN") or args.issues else None
    if not github:
        print("Without GITHUB_TOKEN, passages in README files and releases are not checked.")
    stale = find_all(systems, facts, args.as_of, Pages(github))
    for system_id, reasons in stale.items():
        print(f"{system_id}:", *[f"  - {reason}" for reason in reasons], sep="\n")
    print(f"{len(stale)} system(s) need checking")
    if args.issues:
        for change in sync_issues(github, args.issues, systems, stale):
            print(change)
    return 0


def _lines(args: argparse.Namespace) -> int:
    _, systems = _load_or_exit(args.root)
    chosen = [s for s in systems if s.works and (args.only is None or s.id in args.only)]
    wrong = 0
    for system in chosen:
        problems = wrong_lines(system.works)
        wrong += len(problems)
        print(f"{system.id}: {len(system.works.code)} cited, {len(problems)} not found")
        print(*[f"  - {problem}" for problem in problems], sep="\n", end="\n" if problems else "")
    return 1 if wrong else 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="survey")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="repository folder")
    commands = parser.add_subparsers(dest="command", required=True)

    command = commands.add_parser("validate", help="check all data files")
    command.set_defaults(run=_validate)

    command = commands.add_parser("collect", help="update data/facts from GitHub")
    command.add_argument("--as-of", type=date.fromisoformat, default=datetime.now(UTC).date())
    command.add_argument("--only", nargs="+", metavar="ID", help="only these systems")
    command.add_argument("--source", nargs="+", choices=SOURCES, help="only these sources")
    command.set_defaults(run=_collect)

    command = commands.add_parser("build", help="build the report website")
    command.add_argument("--out", type=Path, default=Path("_site"))
    command.set_defaults(run=_build)

    command = commands.add_parser("edition", help="freeze the report of a month")
    command.add_argument("id", help="the month, for example 2027-01")
    command.add_argument("--out", type=Path, default=Path("_edition"))
    command.add_argument("--notes", type=Path, default=Path("_edition.md"))
    command.set_defaults(run=_edition)

    command = commands.add_parser("stale", help="list data that may be out of date")
    command.add_argument("--as-of", type=date.fromisoformat, default=datetime.now(UTC).date())
    command.add_argument("--issues", metavar="OWNER/REPO", help="keep GitHub issues in step")
    command.set_defaults(run=_stale)

    command = commands.add_parser("lines", help="check the lines of code that works/ cites")
    command.add_argument("--only", nargs="*", metavar="ID", help="only these systems")
    command.set_defaults(run=_lines)

    args = parser.parse_args()
    return args.run(args)
