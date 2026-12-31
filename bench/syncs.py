"""Counts how often a system syncs to disk during single writes, to check what its adapter says
about commits: uv run python -m bench.syncs SYSTEM FOLDER

FOLDER holds the small graph, from `python -m bench small FOLDER`. Needs Docker. strace watches
every process of the system, for a server from a second container."""

import argparse
import importlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

from .system import CPUS, LABEL, MEMORY, docker

SYNCS = ("fsync", "fdatasync", "msync", "syncfs", "sync")
WRITING = ("write", "writev", "pwrite64", "pwritev", "pwritev2")
IMAGE = "graph-survey-strace"
RECIPE = "FROM {}\nRUN apt-get update -qq && apt-get install -y -qq strace\n"
TRACER = ["--cap-add", "SYS_PTRACE", "--security-opt", "seccomp=unconfined"]
# Watches the given processes, or all but itself. First come the files opened so that every write
# to them is synced (O_DSYNC), because those writes count as syncs.
WATCH = f"""
pids=${{1:-$(ls /proc | grep -E '^[0-9]+$' | grep -vx $$)}}
for pid in $pids; do for fd in /proc/$pid/fdinfo/*; do
  flags=$(sed -n 's/^flags:[[:space:]]*//p' "$fd" 2>/dev/null)
  if [ -n "$flags" ] && [ $((0$flags & 010000)) -ne 0 ]; then
    echo "SYNCED FILE ${{fd##*/}}<$(readlink /proc/$pid/fd/${{fd##*/}})>"
  fi
done; done >&2
exec strace -f -y -s 0 -e trace=openat,{",".join(SYNCS + WRITING)} $(printf -- '-p %s ' $pids)
"""


def family(pid: int) -> list[int]:
    """This process and all that it started, because some libraries run in a program beside it."""
    parents = {}
    for path in Path("/proc").glob("[0-9]*/stat"):
        try:  # the name of the program is in brackets and can hold anything
            parents[int(path.parent.name)] = int(path.read_text().rpartition(")")[2].split()[1])
        except OSError:  # it has just ended
            continue
    found = [pid]
    for one in found:
        found += [child for child, parent in parents.items() if parent == one]
    return found


def watchers(kind: str, log: Path) -> list[subprocess.Popen]:
    if kind == "embedded":
        watched = " ".join(map(str, family(os.getpid())))
        commands = [["sh", "-c", WATCH, "watch", watched]]
    else:
        boxes = docker("ps", "-q", "--filter", f"label={LABEL}").split()
        start = ["docker", "run", "--rm", "--label", LABEL, *TRACER]
        commands = [[*start, "--pid", f"container:{x}", IMAGE, "sh", "-c", WATCH] for x in boxes]
    # A file, because strace would stop, and the system with it, when a pipe is full.
    with log.open("a") as file:
        return [subprocess.Popen(command, stderr=file) for command in commands]


def stop(kind: str, running: list[subprocess.Popen]) -> None:
    """Interrupts strace, which then lets go of the processes."""
    if kind == "embedded":
        for one in running:
            one.send_signal(2)
    else:
        for box in docker(
            "ps", "-q", "--filter", f"ancestor={IMAGE}", "--filter", f"label={LABEL}"
        ).split():
            docker("kill", "-s", "INT", box)
    for one in running:
        one.wait(timeout=30)


def count(name: str, data: Path, synced: bool, writes: int) -> None:
    """Runs next to the client. Prints the numbers as one line of JSON."""
    system = importlib.import_module(f"bench.systems.{name}").SYSTEM()
    kind = system.kind
    rows = json.loads((data / "cases.json").read_text())["write_single"][: writes + 1]
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
        folder = Path(temporary).resolve()
        (folder / "files").mkdir()
        (folder / "database").mkdir()
        files = system.convert(data / "people.csv", data / "knows.csv", folder / "files")
        with system.running(folder / "database", synced):
            system.load(*files)
            client = system.connect()
            client.write_one(rows.pop())
            running = watchers(kind, folder / "calls")
            time.sleep(5)
            started = time.monotonic()
            for row in rows:
                client.write_one(row)
            seconds = time.monotonic() - started
            stop(kind, running)
            said = (folder / "calls").read_text(errors="replace")
            client.close()
    direct = set(re.findall(r"SYNCED FILE (.*)", said))
    direct |= set(re.findall(r"openat\(.*O_D?SYNC.*= (\d+<[^>]*>)", said))
    calls = Counter()
    # A file can be open twice, once synced and once not, so its number counts too.
    for call, file in re.findall(r"\b([a-z]\w+)\((\d+<[^>]*>)?", said):
        if call in SYNCS:
            calls[call] += 1
        elif call in WRITING and file in direct:
            calls["synced write"] += 1
    attached = len(re.findall(r"attached", said))
    found = {"writes": len(rows), "seconds": round(seconds, 2), "calls": calls}
    print(json.dumps(found | {"attached": attached}))
    if not attached:
        print(said[-1500:], file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m bench.syncs", description=__doc__)
    parser.add_argument("system")
    parser.add_argument("data", type=Path)
    parser.add_argument("--writes", type=int, default=99, help="fewer, if each takes long")
    parser.add_argument("--inside", choices=("default", "synced"), help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.inside:
        count(options.system, options.data, options.inside == "synced", options.writes)
        return
    from .run import ADAPTERS, PYTHON, ROOT, facts, remove_containers  # needs numpy

    about = facts(options.system)
    build = ["docker", "build", "-q", "-t", IMAGE, "-"]
    recipe = RECIPE.format(PYTHON)
    subprocess.run(build, input=recipe, text=True, check=True, stdout=subprocess.DEVNULL)
    adapter = str((ADAPTERS / f"{options.system}.py").relative_to(ROOT))
    python = ["uv", "run", "-q", "--no-project", "--python", "3.12"]
    python += ["--with-requirements", adapter, "python", "-m", "bench.syncs", options.system]
    limits = ["--cpus", CPUS, "--memory", MEMORY, "--memory-swap", MEMORY, "--label", LABEL]
    if about["platform"]:
        limits += ["--platform", about["platform"]]
    data, asked = options.data.resolve(), ["--writes", str(options.writes)]
    mounts = ["-v", f"{ROOT}:/repo:ro", "-v", f"{data}:/data:ro"]
    mounts += ["-v", "bench-packages:/root/.cache/uv", "-w", "/repo"]
    for mode in ("default", "synced") if about["sync"] == "option" else ("default",):
        if about["kind"] == "server":
            command = [*python, str(data), *asked, "--inside", mode]
        else:
            box = ["docker", "run", "--rm", *TRACER, *limits, *mounts, IMAGE]
            command = [*box, *python, "/data", *asked, "--inside", mode]
        try:
            done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=600)
        finally:
            remove_containers()
        lines = done.stdout.strip().splitlines()
        if done.returncode or not lines:
            sys.exit(f"{options.system}, {mode}: failed\n{done.stderr[-2000:]}")
        found = json.loads(lines[-1])
        total = sum(found["calls"].values())
        claimed = about["sync"] == "default" or mode == "synced"
        # A few calls more or less come from the background work of the system.
        syncs = total >= found["writes"] * 0.95
        if not found["attached"]:
            verdict = "NOT WATCHED"
        elif claimed and not syncs:
            verdict = "DOES NOT SYNC, although its description says so"
        elif syncs and not claimed:
            verdict = "syncs, although its description says that this is not enough or not done"
        else:
            verdict = "as described"
        print(f"{options.system}, {mode}: {verdict}. {json.dumps(found)} {done.stderr[-600:]}")


if __name__ == "__main__":
    main()
