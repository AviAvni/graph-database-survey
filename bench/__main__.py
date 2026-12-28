"""uv run python -m bench SIZE FOLDER   writes the graph and the cases, and checks them
uv run python -m bench --record       writes the checksums again, after a change on purpose"""

import argparse
import hashlib
import json
import sys
import tempfile
import time
from pathlib import Path

from .cases import cases
from .graph import SIZES, generate, write

CHECKSUMS = Path(__file__).with_name("checksums.json")


def prepare(size: str, folder: Path) -> dict[str, str]:
    """Writes people.csv, knows.csv and cases.json. Gives their checksums."""
    graph = generate(SIZES[size])
    checksums = write(graph, folder)
    text = json.dumps(cases(graph), separators=(",", ":")).encode()
    (folder / "cases.json").write_bytes(text)
    return checksums | {"cases.json": hashlib.sha256(text).hexdigest()}


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m bench", description=__doc__)
    parser.add_argument("size", nargs="?", choices=SIZES)
    parser.add_argument("folder", nargs="?", type=Path)
    parser.add_argument("--record", action="store_true")
    options = parser.parse_args()
    if options.record:
        with tempfile.TemporaryDirectory() as folder:
            found = {size: prepare(size, Path(folder) / size) for size in SIZES}
        CHECKSUMS.write_text(json.dumps(found, indent=2) + "\n")
        return
    if not (options.size and options.folder):
        parser.error("give a size and a folder")
    started = time.monotonic()
    found = prepare(options.size, options.folder)
    if found != json.loads(CHECKSUMS.read_text())[options.size]:
        sys.exit("The graph or the answers differ from bench/checksums.json. Do not use them.")
    print(f"{options.size}: matches the recorded checksums, {time.monotonic() - started:.0f} s")


if __name__ == "__main__":
    main()
