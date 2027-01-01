import json
import re
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from packaging.version import Version

from bench import record, run, system
from bench.asking import plain
from bench.measure import Log, Run
from bench.select_systems import SKIPPED, select
from bench.system import Client, Retry, System, Unsupported, in_parts
from bench.workloads import READS, WRITES
from graphsurvey.loader import load_yaml

ROOT = Path(__file__).parent.parent
PEOPLE = {1: ["Person 1", 30, "City 00"], 2: ["Person 2", 40, "City 01"]}
NEW = {"id": 3, "name": "Person 3", "age": 20, "city": "City 00", "friend": 1, "since": 2000}
CASES = {
    "load": {"people": 2, "ages": 70, "relationships": 1, "years": 1990},
    "lookup": [[{"id": 1}, PEOPLE[1]], [{"id": 2}, PEOPLE[2]]],
    "steps_1": [[{"id": 1}, [1, 2]]],
    "shortest_path": [[{"source": 2, "target": 1}, None]],
    "write_single": [NEW],
    "mixed": [[["lookup", {"id": 1}, PEOPLE[1]]], [["write_single", {"row": NEW}, None]]],
}


class Fake(Client):
    """Two people. The first knows the second."""

    def __init__(self, system):
        self.system = system

    def totals(self):
        return self.system.numbers

    def lookup(self, id):
        return tuple(PEOPLE[id])

    def within(self, id, steps):
        raise Unsupported("It has no traversals.")

    def by_city(self, low, high):
        raise NotImplementedError

    def distance(self, source, target):
        return 1

    def write_one(self, row):
        if self.system.refusals:
            self.system.refusals -= 1
            raise Retry
        with self.system.lock:
            added = (1, row["age"], 1, row["since"])
            pairs = zip(self.system.numbers, added, strict=True)
            self.system.numbers = [before + more for before, more in pairs]

    def write_many(self, rows):
        raise ConnectionError("the server went away")


class FakeSystem(System):
    kind = "embedded"
    refusals = 2

    def __init__(self):
        self.numbers = [2, 70, 1, 1990]
        self.lock = threading.Lock()

    @contextmanager
    def running(self, folder, synced):
        yield

    def load(self, people, knows): ...

    def connect(self):
        return Fake(self)

    def disk(self):
        return 0


@pytest.fixture
def outcome(tmp_path, monkeypatch):
    monkeypatch.setattr("bench.measure.WARM_UP", 0)
    fake = Run(FakeSystem(), CASES | {"write_batch": [[NEW]]}, Log(tmp_path / "events.jsonl"))

    def one(workload):
        usable = fake.workload(workload)
        lines = (tmp_path / "events.jsonl").read_text().splitlines()
        return json.loads(lines[-1]) | {"usable": usable}

    return one


def test_right_answers_are_timed(outcome):
    found = outcome("lookup")
    assert found["status"] == "ok" and len(found["first"]) == 2 and len(found["later"]) == 3


def test_a_long_round_is_not_repeated(outcome, monkeypatch):
    monkeypatch.setattr("bench.measure.ONCE", 0)
    found = outcome("lookup")
    assert found["status"] == "ok" and found["later"] == [found["first"]]


def test_a_round_that_takes_too_long_is_stopped(outcome, monkeypatch):
    monkeypatch.setattr("bench.measure.TOO_LONG", 0)
    found = outcome("lookup")
    assert found["status"] == "timeout" and "1 of 2 questions" in found["detail"]
    assert found["usable"] and "first" not in found


def test_a_wrong_answer_has_no_time(outcome):
    found = outcome("shortest_path")
    assert found["status"] == "wrong" and "expected None, got 1" in found["detail"]
    assert "first" not in found and found["usable"]


def test_unsupported_says_why(outcome):
    assert outcome("steps_1")["detail"] == "It has no traversals."


def test_refused_writes_are_tried_again(outcome):
    assert outcome("write_single")["status"] == "ok"


def test_a_failed_write_needs_a_fresh_database(outcome):
    found = outcome("write_batch")
    assert found["status"] == "error" and not found["usable"]


def test_lost_writes_are_wrong(outcome, monkeypatch):
    monkeypatch.setattr(Fake, "write_one", lambda self, row: None)
    found = outcome("write_single")
    assert found["status"] == "wrong" and not found["usable"]


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr("bench.clients.WARM_UP", 0.05)
    monkeypatch.setattr("bench.clients.MEASURED", 0.2)


def test_many_clients_are_counted_and_checked(outcome, quick):
    found = outcome("clients_4")
    assert found["status"] == "ok", found
    assert found["clients"] == 4 and found["rate"] > 0 and found["slowest_client"] > 0
    assert set(found["kinds"]) == {"lookup", "write_single"} and found["retries"] == 2
    assert "added" not in found and "next_id" not in found
    assert outcome("clients_1")["status"] == "ok"


def test_one_wrong_answer_among_many_clients_is_found(outcome, quick, monkeypatch):
    monkeypatch.setattr(Fake, "lookup", lambda self, id: ["Somebody", 1, "City 00"])
    found = outcome("clients_4")
    assert found["status"] == "wrong" and "Somebody" in found["detail"]


def test_writes_that_many_clients_lost_are_found(outcome, quick, monkeypatch):
    monkeypatch.setattr(Fake, "write_one", lambda self, row: None)
    found = outcome("clients_4")
    assert found["status"] == "wrong" and "the totals" in found["detail"]


def test_only_the_form_of_an_answer_is_forgiven():
    assert plain((12.0, [("a", 1.5)])) == [12, [["a", 1.5]]]


SCRIPT = """
import json, os, sys, time
log = open(sys.argv[1] + "/events.jsonl", "a", buffering=1)
def say(**event): log.write(json.dumps(event) + chr(10))
say(start="load"); say(done="load", status="ok", seconds=1, disk=1)
for workload in sys.argv[sys.argv.index("--workloads") + 1:]:
    say(start=workload)
    if workload == "steps_2": os.abort()
    if workload == "aggregate": time.sleep(60)
    if workload == "write_single": say(check="the totals"); time.sleep(2)
    say(done=workload, status="ok")
"""


def test_a_crash_or_a_hang_does_not_stop_the_rest(monkeypatch):
    def command(system, about, data, out, *options):
        return [sys.executable, "-c", SCRIPT, str(out), *options]

    monkeypatch.setattr(run, "command", command)
    monkeypatch.setattr(run, "remove_containers", lambda: None)
    monkeypatch.setitem(run.LIMITS, "request", 1)
    found = run.measure("fake", {}, Path(), synced=False, show=False)
    assert set(found) == {"load", *READS, *WRITES}
    status = {workload: result["status"] for workload, result in found.items()}
    assert status.pop("steps_2") == "crash" and status.pop("aggregate") == "timeout"
    assert set(status.values()) == {"ok"}
    assert found["steps_2"]["detail"] == "It stopped with exit code -6."


# A launcher, as uv is, and the program that it starts, which notices that its server is gone.
LAUNCHER = """
import json, os, subprocess, sys, time
if sys.argv[-1]:
    sys.exit(subprocess.run([sys.executable, "-c", sys.argv[2], *sys.argv[1:], ""]).returncode)
log = open(sys.argv[1] + "/events.jsonl", "a", buffering=1)
log.write(json.dumps({"start": "load"}) + chr(10))
while not os.path.exists(sys.argv[1] + "/gone"): time.sleep(0.01)
log.write(json.dumps({"done": "load", "status": "error", "detail": "lost connection"}) + chr(10))
"""


def test_a_program_that_is_stopped_cannot_blame_the_connection(monkeypatch):
    folders = []

    def command(system, about, data, out, *options):
        folders.append(out)
        return [sys.executable, "-c", LAUNCHER, str(out), LAUNCHER]

    def remove_containers():
        (folders[-1] / "gone").touch()
        time.sleep(0.5)

    monkeypatch.setattr(run, "command", command)
    monkeypatch.setattr(run, "remove_containers", remove_containers)
    monkeypatch.setitem(run.LIMITS, "load", 1)
    load = run.measure("fake", {}, Path(), synced=False, show=False)["load"]
    assert load == {"status": "timeout", "detail": "no answer within 1 seconds", "stage": "load"}


@pytest.mark.parametrize(
    "state, reason",
    [
        ({"Running": True, "OOMKilled": False, "ExitCode": 0}, ""),
        ({"Running": True, "OOMKilled": True, "ExitCode": 0}, system.OUT_OF_MEMORY),
        ({"Running": False, "OOMKilled": False, "ExitCode": 137}, system.OUT_OF_MEMORY),
        ({"Running": False, "OOMKilled": False, "ExitCode": 3}, "stopped with exit code 3"),
    ],
)
def test_one_killed_process_of_a_server_is_noticed(state, reason, monkeypatch):
    """PostgreSQL goes on when one of its processes needed too much memory."""

    def docker(command, *options):
        if command == "inspect":
            return json.dumps(state)
        return "" if state["Running"] and "status=exited" in options else "abc\n"

    monkeypatch.setattr(system, "docker", docker)
    assert reason in system.stopped() and bool(reason) == bool(system.stopped())


def failing_first(tmp_path, code):
    """A program that fails once with this exit code and then works."""
    seen = tmp_path / "seen"
    return f"[ -e {seen} ] && echo it works && exit; touch {seen}; echo 502 >&2; exit {code}"


def test_a_failed_download_of_an_image_is_tried_again(tmp_path, monkeypatch):
    (tmp_path / "docker").write_text(f"#!/bin/sh\n{failing_first(tmp_path, 125)}\n")
    (tmp_path / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    monkeypatch.setattr(system, "PAUSES", (0,))
    assert system.docker("run", "image") == "it works\n"


def test_a_failure_inside_a_container_is_not_tried_again(tmp_path, monkeypatch):
    (tmp_path / "docker").write_text(f"#!/bin/sh\n{failing_first(tmp_path, 1)}\n")
    (tmp_path / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    with pytest.raises(RuntimeError, match="502"):
        system.docker("run", "image")


def test_an_embedded_system_waits_for_its_image_too(tmp_path, monkeypatch):
    tries = []

    def command(name, about, data, out, *options):
        tries.append(name)
        if len(tries) == 1:
            return [sys.executable, "-c", "raise SystemExit(125)"]
        return [sys.executable, "-c", SCRIPT, str(out), *options]

    monkeypatch.setattr(run, "command", command)
    monkeypatch.setattr(run, "remove_containers", lambda: None)
    monkeypatch.setattr(run, "PAUSES", (0,))
    monkeypatch.setitem(run.LIMITS, "request", 1)
    assert run.measure("fake", {}, Path(), synced=True, show=False)["load"]["status"] == "ok"


def test_a_killed_process_ran_out_of_memory():
    assert "4 GB" in run.ended(137, "Pulling fs layer")
    assert run.ended(1, "Traceback\n  File x\nValueError: no\n") == "ValueError: no"


def test_totals_can_be_added_up_from_parts():
    years = {1: 2000, 5_000: 2001, 5_001: 2002, 110_000: 2003}

    def ask(low, high):
        found = [year for id, year in years.items() if low <= id < high]
        return [len(found), sum(found) or None]

    assert in_parts(100_000, ask) == in_parts(100_000, ask, size=10_000) == [4, 8006]


def test_parts_reach_everybody_whom_a_run_adds_to_the_small_graph():
    ids = [*range(1, 11_001), 21_004, 25_000]  # the last ones come from the mixed workload

    def ask(low, high):
        return [sum(low <= id < high for id in ids), 0]

    assert in_parts(len(ids), ask) == [len(ids), 0]


def test_a_system_that_does_not_start_is_reported_once(monkeypatch):
    def command(*_):
        return [sys.executable, "-c", "raise SystemExit('no such image')"]

    monkeypatch.setattr(run, "command", command)
    monkeypatch.setattr(run, "remove_containers", lambda: None)
    found = run.measure("fake", {}, Path(), synced=False, show=False)
    assert found["load"]["stage"] == "start" and "no such image" in found["load"]["detail"]
    assert set(found) == {"load"}


@pytest.mark.parametrize("path", sorted(run.ADAPTERS.glob("[a-z]*.py")), ids=lambda p: p.stem)
def test_every_adapter_describes_itself(path):
    about = run.facts(path.stem)
    probe = Path("probes", f"probe_{path.stem}.py").read_text()
    assert about["kind"] in ("server", "embedded") and about["sync"] in (
        "default",
        "option",
        "none",
    )
    # A new version can be timed before its features are checked, but not the other way round.
    checked = re.search(r'^VERSION = "(.+)"$', probe, re.MULTILINE)[1]
    assert Version(about["version"]) >= Version(checked)


def result(status="ok", version="1.0", detail=""):
    outcome = {"status": status, "seconds": 1.5} | ({"detail": detail} if detail else {})
    about = dict.fromkeys(record.ABOUT, "") | {"version": version, "platform": ""}
    return {
        "system": "fake",
        "size": "small",
        "started": "2026-12-27T10:00:00+00:00",
        "about": about,
        "default": {"load": outcome},
    }


@pytest.fixture
def recorded(tmp_path, monkeypatch):
    monkeypatch.setattr(record, "DATA", tmp_path)
    monkeypatch.setattr(record, "KEPT", tmp_path / "bench")

    def go(result, *options):
        (tmp_path / "results").mkdir(exist_ok=True)
        (tmp_path / "results" / "fake-small-1.json").write_text(json.dumps(result))
        monkeypatch.setattr(sys, "argv", ["record", str(tmp_path / "results"), *options])
        record.main()
        return (tmp_path / "bench" / "fake.json").read_text()

    return go


def test_no_times_are_kept(recorded):
    assert "1.5" not in recorded(result())


@pytest.mark.parametrize(
    "now",
    [result(status="wrong"), result(version="1.1"), result(status="unsupported", detail="No")],
)
def test_a_run_that_differs_from_the_report_fails(recorded, now):
    recorded(result())
    recorded(result(), "--check")
    with pytest.raises(SystemExit):
        recorded(now, "--check")


def test_error_messages_may_differ(recorded):
    recorded(result(status="error", detail="port 1234"))
    recorded(result(status="error", detail="port 5678"), "--check")


def test_kept_questions_are_the_ones_that_are_asked():
    assert Path("data/workloads.json").read_text() == record.questions()
    assert Path("data/more_workloads.json").read_text() == record.more_questions()


def test_every_system_is_measured_or_has_a_reason():
    systems = {path.stem for path in Path("systems").glob("*.yaml")}
    adapters = {path.stem for path in run.ADAPTERS.glob("[a-z]*.py")}
    reasons = set(load_yaml(Path("data/not_measured.yaml")))
    assert adapters | reasons == systems and not adapters & reasons
    assert {path.stem for path in Path("data/bench").glob("*.json")} == adapters


def test_slow_systems_are_skipped_unless_they_are_asked_for():
    systems = ["falkordb", "frogql", "kuzu"]
    skipped = {"frogql": "It takes long."}
    assert select([], systems, skipped) == ["falkordb", "kuzu"]
    assert select(["bench/run.py"], systems, skipped) == ["falkordb", "kuzu"]
    assert select(["bench/systems/frogql.py"], systems, skipped) == ["frogql"]


def test_skipped_systems_have_an_adapter_and_no_times():
    for name in json.loads(SKIPPED.read_text()):
        assert (ROOT / "bench/systems" / f"{name}.py").exists()
        assert not (ROOT / "data/times" / f"{name}.json").exists()


def test_a_change_that_takes_no_part_in_measuring_runs_nothing():
    assert select(["bench/newer.py", "bench/times.py"], ["one", "two"], []) == []
    assert select(["bench/newer.py", "bench/measure.py"], ["one", "two"], []) == ["one", "two"]


@pytest.mark.parametrize(
    "command, reason",
    [("kill -9 $$", system.OUT_OF_MEMORY), ("exit 3", "the program ended with code 3")],
)
def test_a_program_beside_ours_that_linux_killed_needed_too_much_memory(command, reason):
    process = subprocess.Popen(["sh", "-c", command])
    assert str(system.ended(process, "the program")) == reason
