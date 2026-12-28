import json

import pytest

from bench import times


def one_pass(run, slower=1.0, **changes):
    asked = {"status": "ok", "first": [9.0] * 3, "later": [[slower, 2 * slower, 3 * slower]]}
    unsupported = {"status": "unsupported", "detail": "No transactions."}
    return {
        "system": "some",
        "size": "small",
        "run": str(run),
        "started": f"2026-12-{run:02}T10:00:00+00:00",
        "machine": {"processor": times.PROCESSOR, "cpus": 4},
        "about": {"version": "1.0"},
        "default": {
            "load": {"status": "ok", "seconds": 4 * slower, "disk": 10, "memory": 20},
            "lookup": asked,
            "write_single": {"status": "ok", "first": [5.0, 6.0, 7.0]},
            "write_batch": unsupported,
            "mixed": {"status": "ok", "seconds": 2.0, "requests": 4000, "retries": 0},
        },
    } | changes


def passes(count=10, **changes):
    return [one_pass(run, 1 + run / 100, **changes) for run in range(1, count + 1)]


def test_the_middle_pass_and_the_range_are_kept():
    kept = times.summary(passes())
    found = kept["times"]["default"]
    assert (kept["passes"], kept["measured"]) == (10, "2026-12-10")
    assert found["lookup"] == {
        "median": 2.11, "high": 3.165, "first": 9.0, "from": 2.02, "to": 2.2,
    }  # fmt: skip
    assert found["load"]["seconds"] == 4.22 and found["load"]["disk"] == 10
    assert found["mixed"]["rate"] == 2000
    assert "write_batch" not in found


@pytest.mark.parametrize(
    ("results", "reason"),
    [
        (passes(9), "9 results, and 10 passes are needed"),
        (passes()[:9] + passes()[:1], "10 passes are needed"),
        (
            [*passes()[:9], one_pass(10, machine={"processor": "Another", "cpus": 4})],
            "ran on Another",
        ),
        (
            [*passes()[:9], one_pass(10, machine={"processor": times.PROCESSOR, "cpus": 2})],
            "machines with 2 and 4 processors",
        ),
        ([*passes()[:9], one_pass(10, about={"version": "2.0"})], "not the same in every pass"),
        ([*passes()[:9], one_pass(10, default={"load": {"status": "wrong"}})], "wrong"),
    ],
)
def test_results_that_do_not_belong_together_are_refused(results, reason):
    with pytest.raises(ValueError, match=reason):
        times.summary(results)


def test_systems_timed_on_machines_of_another_size_are_not_mixed(tmp_path, monkeypatch):
    results, kept = tmp_path / "results", tmp_path / "times"
    results.mkdir()
    kept.mkdir()
    (kept / "small").mkdir()
    (kept / "small/other.json").write_text('{"cpus": 2}')
    for found in passes():
        (results / f"{found['run']}.json").write_text(json.dumps(found))
    monkeypatch.setattr(times, "TIMES", kept)
    monkeypatch.setattr("sys.argv", ["times", str(results)])
    with pytest.raises(SystemExit, match="other has times from machines with 2 processors"):
        times.main()
    assert not (kept / "small/some.json").exists()
    (kept / "small/other.json").write_text('{"cpus": 4}')
    times.main()
    assert json.loads((kept / "small/some.json").read_text())["cpus"] == 4


def test_what_is_kept_follows_the_rules():
    workflow = (times.DATA.parent / ".github/workflows/timings.yml").read_text()
    assert f"PROCESSOR: {times.PROCESSOR} #" in workflow
    for path in times.TIMES.glob("*/*.json"):
        kept = json.loads(path.read_text())
        assert kept["processor"] == times.PROCESSOR and kept["passes"] >= times.PASSES, path.stem
        assert (times.KEPT / path.name).exists(), path.stem
        assert kept["size"] == path.parent.name, path
    for folder in times.TIMES.iterdir():
        sizes = {json.loads(path.read_text())["cpus"] for path in folder.glob("*.json")}
        assert len(sizes) <= 1


def on_medium(count, **outcomes):
    """Ten passes on the medium graph, of which the first few had these outcomes."""
    found = passes(size="medium")
    for each in found[:count]:
        each["default"] |= outcomes
    return found


def test_a_workload_that_did_not_finish_on_a_bigger_graph_is_kept_with_its_reason():
    late = {"status": "timeout", "detail": "no answer within 120 seconds"}
    kept = times.summary(on_medium(3, lookup=late))
    assert "lookup" not in kept["times"]["default"] and "load" in kept["times"]["default"]
    assert kept["failed"]["default"]["lookup"] == late | {"passes": 3}
    with pytest.raises(ValueError, match="timeout"):
        times.summary([each | {"size": "small"} for each in on_medium(3, lookup=late)])
    with pytest.raises(ValueError, match="wrong"):
        times.summary(on_medium(1, lookup={"status": "wrong", "detail": "expected 5"}))


def test_nothing_else_is_kept_when_the_graph_did_not_load():
    results = on_medium(0)
    for each in results:
        each["default"] = {"load": {"status": "timeout", "detail": "too slow"}}
    kept = times.summary(results)
    assert kept["times"] == {} and list(kept["failed"]["default"]) == ["load"]
