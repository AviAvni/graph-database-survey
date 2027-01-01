"""Measures one system: uv run python -m bench.run SYSTEM SIZE

Prepares the graph, starts bench/measure.py, and starts it again without the current workload if the
database crashes or hangs. Writes one JSON file with every single time."""

import argparse
import ast
import json
import os
import platform
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

from . import clients, pokec, search
from .graph import SIZES
from .system import CPUS, KILLED, LABEL, MEMORY, NOT_MADE, OUT_OF_MEMORY, PAUSES
from .workloads import READS, WRITES

ROOT = Path(__file__).parent.parent
ADAPTERS = Path(__file__).with_name("systems")
# Embedded systems run in this container, to give them the same limits as the servers.
PYTHON = (
    "ghcr.io/astral-sh/uv:python3.12-trixie"
    "@sha256:9ae436dd0e186dd3cbe3243a80008e692411bf2aac115898d3835f2e8307f5df"
)
# What is measured in one go: the reads, and the writes, which run in both durability modes.
SUITES = {
    "main": (READS, WRITES),
    "clients": ([], clients.WORKLOADS),
    "vectors": (search.WORKLOADS, []),
    "pokec": (pokec.READS, pokec.WRITES),  # on another graph, a real one
}
# What an adapter says about one part only, so it is not in the results of the others.
EXTRAS = {"clients": "faster_client", "vectors": "vectors"}
LIMITS = {"start": 600, "load": 1200, "check": 1200, "request": 120}  # seconds


def facts(system: str) -> dict:
    """The descriptions in an adapter, read without importing it and its dependencies."""
    tree = ast.parse((ADAPTERS / f"{system}.py").read_text())
    found = {"platform": "", "note": ""}
    names = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            try:
                names[node.targets[0].id] = ast.literal_eval(node.value)
            except ValueError:
                pass
    wanted = ("name", "version", "kind", "client", "loader", "defaults", "synced", "sync")
    found |= {key: names[key] for key in wanted}
    optional = ("platform", "note", *EXTRAS.values())
    return found | {key: names[key] for key in optional if key in names}


def machine() -> dict:
    info = Path("/proc/cpuinfo")
    lines = info.read_text().splitlines() if info.exists() else []
    model = next((x.split(":")[1].strip() for x in lines if x.startswith("model name")), "")
    return {"processor": model or platform.processor(), "cpus": os.cpu_count()}


def remove_containers() -> None:
    names = subprocess.run(
        ["docker", "ps", "-aq", "--filter", f"label={LABEL}"], capture_output=True, text=True
    ).stdout.split()
    if names:
        subprocess.run(["docker", "rm", "-f", "-v", *names], capture_output=True)
    listed = ["docker", "network", "ls", "-q", "--filter", f"label={LABEL}"]
    networks = subprocess.run(listed, capture_output=True, text=True).stdout.split()
    if networks:
        subprocess.run(["docker", "network", "rm", *networks], capture_output=True)


def command(system: str, about: dict, data: Path, out: Path, *options: str) -> list[str]:
    adapter = f"bench/systems/{system}.py"
    python = ["uv", "run", "-q", "--no-project", "--python", "3.12"]
    if clients.WORKLOADS[0] in options and about.get("faster_client"):
        python += ["--with", about["faster_client"]]
    python += ["--with-requirements", adapter, "python"]
    measure = ["-m", "bench.measure", system]
    if about["kind"] == "server":
        return [*python, *measure, str(data), str(out), *options]
    limits = ["--cpus", CPUS, "--memory", MEMORY, "--memory-swap", MEMORY, "--label", LABEL]
    if about["platform"]:
        limits += ["--platform", about["platform"]]
    mounts = [
        f"{ROOT}:/repo:ro",
        f"{data}:/data:ro",
        f"{out}:/out",
        "bench-packages:/root/.cache/uv",
    ]
    volumes = [part for mount in mounts for part in ("-v", mount)]
    start = ["docker", "run", "--quiet", "--rm", "-w", "/repo", *limits, *volumes, PYTHON]
    return [*start, *python, *measure, "/data", "/out", *options]


def watch(process: subprocess.Popen, out: Path) -> str:
    """Waits for the end, or until nothing has moved for too long."""
    events, pulse = out / "events.jsonl", out / "pulse"
    began = time.time()
    while process.poll() is None:
        time.sleep(0.5)
        text = events.read_text() if events.exists() else ""
        stage = "start" if not text else "load" if '"done": "load"' not in text else "request"
        if '"check"' in text.rpartition('"start"')[2]:  # counting everything after a write
            stage = "check"
        moved = max(began, pulse.stat().st_mtime if pulse.exists() else 0)
        if time.time() - moved > LIMITS[stage]:
            return f"no answer within {LIMITS[stage]} seconds"
    return ""


def stop(process: subprocess.Popen) -> None:
    """Also stops what the process has started. The program that measures is started by uv, and
    would otherwise still report that its server is gone."""
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()


def ended(code: int, said: str) -> str:
    """Why the process ended, from its exit code or the last line that it printed."""
    if code == KILLED:
        return OUT_OF_MEMORY
    lines = [line.strip() for line in said.splitlines() if line.strip()]
    return lines[-1][:1000] if lines else f"It stopped with exit code {code}."


def measure(
    system: str, about: dict, data: Path, synced: bool, show: bool, suite: str = "main"
) -> dict:
    """The outcome of every workload in one durability mode."""
    reads, writes = SUITES[suite]
    waiting = [*writes] if synced else [*reads, *writes]
    done: dict[str, dict] = {}
    pauses = [*PAUSES]
    while waiting:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
            out = Path(temporary).resolve()
            options = [*(["--synced"] if synced else []), "--workloads", *waiting]
            with (out / "output").open("w+") as output:
                process = subprocess.Popen(
                    command(system, about, data, out, *options),
                    cwd=ROOT,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                try:
                    late = watch(process, out)
                finally:
                    stop(process)
                    remove_containers()
                output.seek(0)
                said = output.read()[-3000:]
            log = out / "events.jsonl"
            events = [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
        if show or process.returncode:
            print(said, file=sys.stderr)
        if process.returncode == NOT_MADE and not events and pauses:
            time.sleep(pauses.pop(0))
            continue
        started = [event["start"] for event in events if "start" in event]
        for event in events:
            if "done" in event:
                name = event.pop("done")
                if name != "load" or "load" not in done:
                    done[name] = event
        if not started or (started == ["load"] and done.get("load", {}).get("status") != "ok"):
            stage = "load" if started else "start"
            detail = late or ended(process.returncode, said)
            default = {"status": "timeout" if late else "error", "detail": detail}
            done.setdefault("load", default | {"stage": stage})
            return done
        if started[-1] not in done:
            detail = late or ended(process.returncode, said)
            done[started[-1]] = {"status": "timeout" if late else "crash", "detail": detail}
        left = [workload for workload in waiting if workload not in done]
        if left == waiting:
            raise RuntimeError(f"{system} made no progress")
        waiting = left
    return done


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m bench.run", description=__doc__)
    parser.add_argument("system", choices=sorted(p.stem for p in ADAPTERS.glob("[a-z]*.py")))
    parser.add_argument("size", choices=SIZES)
    parser.add_argument("--data", type=Path, help="keeps the graph here and uses it again")
    parser.add_argument("--out", type=Path, default=Path("results"))
    parser.add_argument("--run", default="1", help="a name for this run, to tell repeats apart")
    parser.add_argument("--suite", choices=SUITES, default="main")
    parser.add_argument("--show", action="store_true", help="prints what the system prints")
    options = parser.parse_args()
    about = facts(options.system)
    with tempfile.TemporaryDirectory() as temporary:
        kept = (options.data or Path(temporary)).resolve()
        data = kept / (f"pokec-{options.size}" if options.suite == "pokec" else options.size)
        if not (data / "cases.json").exists():
            module = "bench.pokec_data" if options.suite == "pokec" else "bench"
            prepare = [sys.executable, "-m", module, options.size, str(data)]
            subprocess.run(prepare, cwd=ROOT, check=True)
        if options.suite == "vectors" and not (data / "vectors.json").exists():
            prepare = [sys.executable, "-m", "bench.vectors", options.size, str(data)]
            subprocess.run(prepare, cwd=ROOT, check=True)
        ways = (options.show, options.suite)
        shown = EXTRAS.get(options.suite, "")
        result = {
            "system": options.system,
            "size": options.size,
            "suite": options.suite,
            "run": options.run,
            "started": datetime.now(UTC).isoformat(timespec="seconds"),
            "commit": os.environ.get("GITHUB_SHA", ""),
            "machine": machine() | {"limits": {"cpus": CPUS, "memory": MEMORY}},
            "about": {k: about[k] for k in about if k == shown or k not in EXTRAS.values()},
            "default": measure(options.system, about, data, False, *ways),
        }
        if about["sync"] == "option" and SUITES[options.suite][1]:
            result["synced"] = measure(options.system, about, data, True, *ways)
    options.out.mkdir(parents=True, exist_ok=True)
    suite = "" if options.suite == "main" else f"-{options.suite}"
    path = options.out / f"{options.system}-{options.size}{suite}-{options.run}.json"
    path.write_text(json.dumps(result, separators=(",", ":")) + "\n")
    bad = 0
    for mode in ("default", "synced"):
        for workload, outcome in result.get(mode, {}).items():
            bad += outcome["status"] != "ok"
            print(f"{mode:8}{workload:14} {outcome['status']:12}{brief(outcome)}")
    print(f"{about['name']} {about['version']}, {options.size}: {bad} without a result")


def brief(outcome: dict) -> str:
    """One line for the log. The report has its own numbers."""
    if outcome["status"] != "ok":
        return outcome.get("detail", "").replace("\n", " ")[:200]
    if "disk" in outcome:
        return f"{outcome['seconds']:.2f} s, {outcome['disk'] / 1e6:.1f} MB on disk"
    if "clients" in outcome:
        used, busy = outcome.get("database_processors"), outcome.get("machine_busy")
        return (
            f"{outcome['rate']:.0f} requests per second, median {outcome['median']:.2f} ms, "
            f"99th percentile {outcome['high']:.2f} ms, {outcome['retries']} retries, "
            f"database used {used} processors, machine {busy} busy"
        )
    if "requests" in outcome:
        rate = outcome["requests"] / outcome["seconds"]
        return f"{rate:.0f} requests per second, {outcome['retries']} retries"
    times = sorted(time for passed in outcome.get("later") or [outcome["first"]] for time in passed)
    middle, high = times[len(times) // 2], times[len(times) * 99 // 100]
    return f"median {middle:.3f} ms, 99th percentile {high:.3f} ms"


if __name__ == "__main__":
    main()
