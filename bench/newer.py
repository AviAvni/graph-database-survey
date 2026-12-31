"""Moves adapters to the newest versions of their systems.

python3 -m bench.newer                 says which adapters are behind data/facts
python3 -m bench.newer --write [NAMES] changes them, and prints JSON: what changed and what a
                                       person has to do

The old version is replaced wherever the adapter names it. The digest of an image is looked up
again. An adapter that has other checksums is left alone, because somebody has to decide which
file is the right one."""

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from .run import facts

ROOT = Path(__file__).parent.parent
ADAPTERS = Path(__file__).with_name("systems")
DIGEST = r"[0-9a-f]{64}"
# "name:tag@sha256:digest", which may be split over lines between the tag and the digest.
IMAGE = re.compile(rf'(?P<name>[\w./-]+:[\w.-]+)(?P<gap>"\s*")?@sha256:(?P<digest>{DIGEST})')


class ByHand(Exception):
    """Why a person has to change this adapter."""


def digest_of(image: str) -> str:
    """What the registry says that this name stands for today."""
    command = ["docker", "buildx", "imagetools", "inspect", image, "--format", "{{json .Manifest}}"]
    done = subprocess.run(command, capture_output=True, text=True)
    if done.returncode:
        raise ByHand(f"There is no image {image}.")
    return json.loads(done.stdout)["digest"].removeprefix("sha256:")


def on_pypi(version: str) -> str:
    """How PyPI writes a version: 0.1.0-alpha.31 is 0.1.0a31 there."""
    short = {"alpha": "a", "beta": "b", "rc": "rc"}
    return re.sub(r"-(alpha|beta|rc)\.?(\d+)", lambda found: short[found[1]] + found[2], version)


def moved(text: str, old: str, new: str, look_up: Callable[[str], str] = digest_of) -> str:
    """The text of an adapter for the new version."""
    before = {found["name"]: found["digest"] for found in IMAGE.finditer(text)}
    others = set(re.findall(rf"\b{DIGEST}\b", text)) - set(before.values())
    if others:
        raise ByHand("It checks files that it downloads, and their checksums have to be replaced.")
    for write in (str, on_pypi):
        text = re.sub(rf"(?<![\d.]){re.escape(write(old))}(?!\d|\.\d)", write(new), text)
    if f'version = "{new}"' not in text:
        raise ByHand("The adapter does not say its version in the usual way.")
    if before and before.keys() == {found["name"] for found in IMAGE.finditer(text)}:
        raise ByHand("Its image has a version number of its own.")

    def fresh(found: re.Match) -> str:
        if found["name"] in before:  # an image whose name has another version, or none
            return found[0]
        return found[0].replace(found["digest"], look_up(found["name"]))

    return IMAGE.sub(fresh, text)


def behind() -> dict[str, tuple[str, str]]:
    """The systems whose newest version has not been measured: what we have and what there is."""
    skipped = json.loads((ROOT / "data" / "skipped.json").read_text())
    found = {}
    for path in sorted(ADAPTERS.glob("[a-z]*.py")):
        known = json.loads((ROOT / "data" / "facts" / f"{path.stem}.json").read_text())
        ours, newest = facts(path.stem)["version"], known["version"]["version"]
        if newest and newest != ours and path.stem not in skipped:
            found[path.stem] = (ours, newest)
    return found


def main() -> None:
    parser = argparse.ArgumentParser(prog="python3 -m bench.newer")
    parser.add_argument("systems", nargs="*")
    parser.add_argument("--write", action="store_true")
    options = parser.parse_args()
    waiting = behind()
    if unknown := set(options.systems) - waiting.keys():
        print(f"Not behind: {', '.join(sorted(unknown))}", file=sys.stderr)
    done, by_hand = {}, {}
    for system, (old, new) in waiting.items():
        if options.systems and system not in options.systems:
            continue
        print(f"{system}: {old}, and {new} is out", file=sys.stderr)
        if not options.write:
            continue
        path = ADAPTERS / f"{system}.py"
        try:
            path.write_text(moved(path.read_text(), old, new))
            done[system] = [old, new]
        except ByHand as reason:
            by_hand[system] = [old, new, str(reason)]
    if options.write:
        print(json.dumps({"done": done, "by_hand": by_hand}))


if __name__ == "__main__":
    main()
