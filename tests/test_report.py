import csv
import io
import json
import re
import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest
from markupsafe import escape

from graphsurvey.collect import full_months
from graphsurvey.loader import load_yaml
from graphsurvey.report import _reason, build, count_probed, growth_start
from graphsurvey.trends import compare_years, trend_view
from graphsurvey.validate import load_survey

ROOT = Path(__file__).parent.parent
MAC_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which(MAC_CHROME)


@pytest.fixture
def copy(copy_of_survey):
    return copy_of_survey


def site(root, name="site"):
    checklist, systems, problems = load_survey(root)
    assert not problems
    missing = build(root, checklist, systems, root / name)
    pages = {
        str(p.relative_to(root / name)): p.read_text()
        for p in sorted((root / name).rglob("*"))
        if p.is_file() and p.suffix not in {".png", ".woff2"}
    }
    return pages, missing


def edit(path, change):
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))


def test_every_name_has_its_logo(copy):
    pages, _ = site(copy)
    systems = load_survey(copy)[1]
    drawn = {path.stem for path in (copy / "site/logos").glob("*.png")}
    assert drawn == {path.stem for path in (ROOT / "logos").glob("*.png")}
    assert drawn == set(load_yaml(ROOT / "logos/sources.yaml")) <= {s.id for s in systems}
    for system in systems:
        picture = f'logos/{system.id}.png"' if system.id in drawn else 'class="logo letter"'
        heading = re.search(r"<h1.*?</h1>", pages[f"systems/{system.id}.html"])[0]
        assert picture in heading and system.name in heading
        for name, page in pages.items():
            if "/" in name or not name.endswith(".html"):
                continue
            for link in re.findall(rf'<a href="systems/{system.id}\.html">.*?</a>', page):
                assert picture in link, (name, link)


def test_same_data_gives_an_identical_site(copy):
    assert site(copy, "one") == site(copy, "two")


def test_every_system_is_listed_and_every_link_works(copy):
    pages, missing = site(copy)
    assert missing == []
    systems = load_survey(copy)[1]
    for page in (
        "index.html",
        "find.html",
        "compare.html",
        "popularity.html",
        "activity.html",
        "trends.html",
        "code.html",
        "maps.html",
        "licences.html",
    ):
        for system in systems:
            assert f'href="systems/{system.id}.html"' in pages[page], (page, system.id)
    for name, html in pages.items():
        if name.endswith(".html"):
            for link in re.findall(r'(?:href|src)="(?!https?:)([^"#?]+)[^"]*"', html):
                target = (copy / "site" / name).parent / link
                assert target.exists(), (name, link)


def test_numbers_match_the_facts(copy):
    pages, _ = site(copy)
    facts = json.loads((copy / "data/facts/neo4j.json").read_text())
    for number in (facts["github"]["stars"], facts["code"]["lines"]["product"]):
        assert f"{number:,}" in pages["systems/neo4j.html"]
    row = next(line for line in pages["survey.csv"].splitlines() if line.startswith("neo4j,"))
    assert f",{facts['github']['stars']}," in row


def test_old_values_are_marked(copy):
    edit(copy / "data/facts/kuzu.json", lambda d: d["version"].update(as_of="2026-01-05"))
    pages, _ = site(copy)
    text = "Version could not be updated. Shown as of 5 Jan 2026."
    assert text in pages["systems/kuzu.html"]
    assert text not in pages["systems/neo4j.html"]


# These tests bring their own numbers: CI also runs them on every new collection.
AS_OF = date(2026, 12, 27)
MONTHS = [f"{month:%Y-%m}" for month in full_months(AS_OF)]


def trend_of(system_id, commits, releases=None, created="2016-04-29"):
    system = next(s for s in load_survey(ROOT)[1] if s.id == system_id)
    trend = {"commits": commits, "releases": releases or {}}
    return trend_view(system, {"github": {"created": created}, "trend": trend}, AS_OF)


def test_months_missing_after_an_outage_are_unknown_not_zero(copy):
    trend = trend_of("neo4j", {month: 10 for month in MONTHS[:-1]})
    last = {"classes": "unknown", "text": "Nov 2026: not collected", "height": 0}
    assert trend["cells"][-1] == last
    assert [year["commits"]["count"] for year in trend["years"]] == [None, 120, 120]
    for facts in (copy / "data/facts").glob("*.json"):
        edit(facts, lambda d: d["trend"]["commits"].pop(max(d["trend"]["commits"])))
    assert "not collected" in site(copy)[0]["trends.html"]


def test_work_from_a_forked_project_is_not_credited():
    # AgensGraph: commits before July 2025 are mostly PostgreSQL's, its releases are its own.
    commits = {month: 300 if month < "2025-07" else 2 for month in MONTHS}
    trend = trend_of("agensgraph", commits, {"2.15.0": "2024-12-05"})
    assert trend["summary"] == "Busiest month: Jul 2025, 2 commits"
    assert [cell["classes"] for cell in trend["cells"][11:20]] == (
        ["other", "other release"] + ["other"] * 6 + ["own"]
    )
    assert [year["commits"] for year in trend["years"]] == [
        {"count": 24, "partial": False},
        {"count": 10, "partial": True},
        {"count": None, "partial": False},
    ]
    assert [year["releases"]["count"] for year in trend["years"]] == [0, 1, 0]


def test_history_older_than_the_repository_is_not_credited():
    releases = {"0.11.0": "2025-07-13", "0.12.0": "2025-11-04"}
    trend = trend_of("ladybugdb", dict.fromkeys(MONTHS, 5), releases, created="2025-10-05")
    assert trend["cells"][19]["classes"] == "other release before"
    assert trend["cells"][23]["classes"] == "own release"
    assert trend["years"][1]["releases"] == {"count": 1, "partial": True}


def test_projects_without_release_tags_have_no_release_count():
    trend = trend_of("turbolynx", dict.fromkeys(MONTHS, 5))
    assert {year["releases"]["count"] for year in trend["years"]} == {None}


def test_a_project_younger_than_the_last_full_month_is_not_called_idle():
    view = trend_of("kuzu", {month: 0 for month in MONTHS}, created="2026-12-23")
    assert view["summary"] == "Started in Dec 2026. The chart has only whole months"


def test_newer_values_are_not_called_outdated(copy):
    edit(copy / "data/collection.json", lambda d: d.update(as_of="2026-12-20"))
    assert "could not be updated" not in site(copy)[0]["systems/kuzu.html"]


def test_partial_years_are_not_compared():
    def view(last, before, partial=False):
        years = [{"count": last, "partial": False}, {"count": before, "partial": partial}]
        return {"years": [{"commits": year} for year in years]}

    views = [view(5, 1), view(1, 5), view(5, 1, partial=True), view(5, None), view(None, 5)]
    assert compare_years(views) == {"more": 1, "total": 2}


def test_failures_are_listed(copy):
    failure = {"system": "kuzu", "source": "code", "error": "git clone: <gone>"}
    edit(copy / "data/collection.json", lambda d: d["failures"].append(failure))
    assert "kuzu, code: git clone: &lt;gone&gt;" in site(copy)[0]["method.html"]


def test_system_without_facts_is_named_not_shown_as_zero(copy):
    (copy / "data/facts/kuzu.json").unlink()
    pages, missing = site(copy)
    assert missing == ["Kuzu"]
    assert "No data collected yet for Kuzu." in pages["index.html"]
    assert "systems/kuzu.html" not in pages


def test_maintainer_is_disclosed_on_every_page(copy):
    for name, html in site(copy)[0].items():
        if name.endswith(".html"):
            assert "works on FalkorDB" in html, name


@pytest.mark.parametrize(
    ("dates", "start"),
    [
        (["2026-12-27"], None),
        (["2026-12-06", "2026-12-27"], None),
        (["2026-11-29", "2026-12-06", "2026-12-27"], "2026-11-29"),
        (["2026-09-01", "2026-09-28", "2026-10-05", "2026-12-27"], "2026-09-28"),
    ],
)
def test_growth_start(dates, start):
    assert growth_start(dates, date(2026, 12, 27)) == start


def test_star_growth_uses_our_own_counts(copy):
    stars = json.loads((copy / "data/facts/kuzu.json").read_text())["github"]["stars"]
    edit(copy / "data/collection.json", lambda d: d.update(as_of=str(AS_OF)))
    counts = f"date,system,stars\n2026-12-27,kuzu,{stars}\n"
    (copy / "data/stars.csv").write_text(counts)
    assert "Change since" not in site(copy)[0]["popularity.html"]
    (copy / "data/stars.csv").write_text(counts + f"2026-09-01,kuzu,{stars - 1234}\n")
    pages, _ = site(copy)
    assert "Change since 1 Sep 2026" in pages["popularity.html"]
    assert "+1,234" in pages["popularity.html"]


def test_feature_entries_are_shown_with_their_source(copy):
    pages, _ = site(copy)
    entry = next(s for s in load_survey(copy)[1] if s.id == "relate").features["vector_index"]
    assert entry.note in pages["systems/relate.html"]
    assert f'href="{entry.evidence}"' in pages["systems/relate.html"]
    assert 'href="systems/relate.html#vector_index"' in pages["features.html"]
    assert 'id="vector_index"' in pages["systems/relate.html"]


def test_systems_without_entries_are_not_shown_as_no(copy):
    path = copy / "systems/relate.yaml"
    path.write_text(path.read_text().split("features:")[0] + "features: {}\n")
    pages, _ = site(copy)
    assert "features have been assessed yet" in pages["systems/relate.html"]
    assert "systems/relate.html#" not in pages["features.html"]


def test_method_page_counts_answers_confirmed_by_running(copy):
    systems = load_survey(copy)[1]
    probed = count_probed(systems)
    assert probed["systems"] + len(probed["missing"]) == len(systems)
    entries = [entry for system in systems for entry in system.features.values()]
    assert probed["answers"] == sum(entry.confirmed_by_run for entry in entries)
    pages, _ = site(copy)
    assert f"run {probed['systems']} of the {len(systems)} systems" in pages["method.html"]


def test_benchmark_problems_are_shown_with_their_reason(copy):
    def change(kept):
        kept["outcomes"]["default"]["steps_3"] = {"status": "wrong", "detail": "expected 5"}
        del kept["outcomes"]["default"]["mixed"]

    edit(copy / "data" / "bench" / "neo4j.json", change)
    pages, _ = site(copy)
    problems = pages["timings.html"].split("<h2>Workloads that did not work</h2>")[1]
    neo4j = problems.split('<a href="systems/neo4j.html">')[1].split("<dt>")[0]
    assert "wrong. expected 5" in neo4j and "not reached" in neo4j
    assert neo4j.count("<dd>") == 2
    assert "expected 5" in pages["systems/neo4j.html"]
    assert "1 system gave a wrong answer" in problems


def test_a_failure_only_with_synced_commits_is_not_hidden(copy):
    def change(kept):
        kept["outcomes"]["synced"]["mixed"] = {"status": "crash", "detail": "gone"}

    edit(copy / "data" / "bench" / "falkordb.json", change)
    assert "crashed when synced" in site(copy)[0]["timings.html"]


def test_systems_that_are_not_measured_say_why(copy):
    pages, _ = site(copy)
    assert "forbids competitive analysis" in pages["systems/memgraph.html"]
    (copy / "data" / "bench" / "neo4j.json").unlink()
    assert "Not measured yet." in site(copy, "without")[0]["systems/neo4j.html"]


def timed(copy, system, workloads, mode="default", first=None, size="small", failed=None):
    """Keeps made-up times for one system: the middle, the lowest and the highest pass."""
    about = json.loads((copy / "data/bench" / f"{system}.json").read_text())
    path = copy / "data/times" / size / f"{system}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    kept = json.loads(path.read_text()) if path.exists() else {"times": {}}
    kept |= {"version": about["version"], "size": size, "measured": "2026-12-27", "passes": 10}
    kept["cpus"] = 4
    kept["times"][mode] = {
        id: {"median": a, "high": 2 * a, "from": b, "to": c} for id, (a, b, c) in workloads.items()
    }
    if "load" in workloads:
        kept["times"][mode]["load"] |= {"disk": 10**6, "memory": 10**7}
    if failed:
        kept["failed"] = {mode: failed}
    if first:
        for time in kept["times"][mode].values():
            time["first"] = first
    path.write_text(json.dumps(kept))


def section(html, id):
    return html.split(f'<h2 id="{id}">')[1].split("</section>")[0]


@pytest.fixture
def untimed(copy):
    shutil.rmtree(copy / "data/times", ignore_errors=True)
    return copy


def test_times_are_shown_apart_and_uneven_ones_are_marked(untimed):
    timed(untimed, "falkordb", {"lookup": (0.24, 0.23, 0.25)})
    timed(untimed, "kuzu", {"lookup": (0.9, 0.8, 1.2)})
    lookup = section(site(untimed)[0]["timings.html"], "lookup")
    servers, embedded = lookup.split("<caption>Embedded</caption>")
    assert "FalkorDB" in servers and "Kuzu" in embedded and "Kuzu" not in servers
    assert "Uneven, 50%" in embedded and "Uneven" not in servers
    assert "1 of the 2 results" in site(untimed)[0]["timings.html"]


def test_first_and_repeated_answers_are_shown_together(untimed):
    timed(untimed, "nornicdb", {"steps_3": (0.57, 0.55, 0.6)}, first=9.6)
    pages = site(untimed)[0]
    table = section(pages["timings.html"], "steps_3")
    assert "First time" in table and ">9.60<" in table and ">0.57<" in table
    assert ">9.60<" in pages["systems/nornicdb.html"] and ">0.57<" in pages["systems/nornicdb.html"]
    assert "<h3>Times</h3>" not in pages["systems/kuzu.html"]


def test_every_restricted_licence_is_explained():
    for system in load_survey(ROOT)[1]:
        assert system.license.osi_approved or system.license.note, system.id


def test_synced_and_unsynced_writes_are_never_in_one_table(untimed):
    timed(untimed, "falkordb", {"write_single": (0.35, 0.34, 0.36)})  # has a setting for it
    timed(untimed, "falkordb", {"write_single": (0.61, 0.6, 0.62)}, mode="synced")
    timed(untimed, "neo4j", {"write_single": (2.6, 2.5, 2.7)})  # always syncs
    timed(untimed, "orientdb", {"write_single": (1.9, 1.8, 1.95)})  # never syncs
    page = site(untimed)[0]["timings.html"]
    synced, not_synced = (
        section(page, "write_single_synced"),
        section(page, "write_single_not_synced"),
    )
    assert "0.61" in synced and "Neo4j" in synced and "OrientDB" not in synced
    assert "0.35" in not_synced and "OrientDB" in not_synced and "Neo4j" not in not_synced


def test_each_graph_size_has_its_own_page(untimed):
    late = {"status": "timeout", "detail": "no answer within 120 seconds", "passes": 10}
    timed(untimed, "falkordb", {"lookup": (0.24, 0.23, 0.25)})
    pages = site(untimed, "one")[0]
    assert "timings-medium.html" not in pages and "Medium graph" not in pages["timings.html"]
    timed(untimed, "falkordb", {"lookup": (0.77, 0.76, 0.78)}, size="medium")
    timed(untimed, "kuzu", {"steps_1": (0.9, 0.8, 1.2)}, size="medium", failed={"lookup": late})
    pages = site(untimed)[0]
    small, medium = pages["timings.html"], pages["timings-medium.html"]
    assert "0.77" not in small and 'href="timings-medium.html"' in small
    assert "0.24" not in medium and "0.77" in medium and "100,000 people" in medium
    assert "No answer within 120 seconds." in medium and "No answer within" not in small
    assert ">0.24<" in pages["systems/falkordb.html"] and ">0.77<" in pages["systems/falkordb.html"]
    assert "No answer within 120 seconds." in pages["systems/kuzu.html"]
    assert "0.24" in pages["compare.html"] and "0.77" in pages["compare.html"]
    assert pages["compare.html"].count("Did not finish") == 1
    assert "In 10 of 10 passes. No answer within 120 seconds." in pages["compare.html"]
    lines = list(csv.DictReader(io.StringIO(pages["timings.csv"])))
    assert [(line["graph"], line["system"], line["time"], line["result"]) for line in lines] == [
        ("small", "falkordb", "0.24", "timed"),
        ("medium", "falkordb", "0.77", "timed"),
        ("medium", "kuzu", "", "did not finish"),
        ("medium", "kuzu", "0.9", "timed"),
    ]
    assert (lines[2]["failed_passes"], lines[2]["passes"]) == ("10", "10")
    assert lines[2]["reason"] == "No answer within 120 seconds."


@pytest.mark.parametrize(
    ("detail", "shown"),
    [
        ("no answer within 120 seconds", "No answer within 120 seconds."),
        ("It needed more than 4 GB of memory.", "It needed more than 4 GB of memory."),
        (
            'RuntimeError: 400 {"exception":"a.B","message":"Used \\"too\\" much","x":1}',
            'Used "too" much.',
        ),
        (
            "ExecuteError: ExecuteError. err_code: -1, err_msg: Memory is full..\nQuery: X",
            "Memory is full.",
        ),
        ("E: err_msg: std::runtime_error: std::runtime_error: Memory is full.", "Memory is full."),
        ("ValueError: bad id: 5", "Bad id: 5."),
        (
            "ExecuteError: err_code: -1005, err_msg: GraphMemoryExceeded: (-2600).\nQuery: X",
            "Its query service needed more than its share of the memory, which is 1.5 of the 4 GB.",
        ),
        (
            "TransientError: {message: cypher_rows rejected by admission control: actual 250001 "
            "exceeds limit 250000} {gql_status: 5}",
            "It stops a question that needs more than 250,000 rows on the way to the answer. "
            "The server has no setting for this limit.",
        ),
    ],
)
def test_a_reason_is_the_message_of_the_error(detail, shown):
    assert _reason(detail) == shown


def test_times_of_another_version_are_not_shown(untimed):
    timed(untimed, "falkordb", {"lookup": (0.24, 0.23, 0.25)})
    timed(untimed, "kuzu", {"lookup": (0.9, 0.8, 1.2)})
    edit(untimed / "data/times/small/kuzu.json", lambda d: d.update(version="0.1"))
    page = site(untimed)[0]["timings.html"]
    assert "Kuzu" not in section(page, "lookup")
    assert "Kuzu" in page.split("<h2>Not timed yet</h2>")[1].split("</dl>")[0]


def test_without_times_the_pages_say_so(untimed):
    pages, _ = site(untimed)
    assert "No system has been timed yet" in pages["timings.html"]
    assert "Workloads that did not work" in pages["timings.html"]


def test_every_system_can_be_found_by_need_and_compared(untimed):
    timed(untimed, "nornicdb", {"steps_3": (0.57, 0.55, 0.6)}, first=9.6)
    pages = site(untimed)[0]
    systems = {system.id: system for system in load_survey(untimed)[1]}
    rows = re.findall(r'<tr id="find-(\w+)"[^>]* data-answers="([^"]*)"', pages["find.html"])
    assert {id for id, _ in rows} == systems.keys()
    needs = set(re.findall(r'name="need" value="(\w+)"', pages["find.html"]))
    for id, answers in rows:
        answers = dict(answer.split(":") for answer in answers.split())
        assert answers.keys() == needs
        assert all(systems[id].features[need].value == answers[need] for need in needs)
    head = pages["compare.html"].split("<thead>")[1].split("</thead>")[0]
    assert set(re.findall(r'data-system="(\w+)"', head)) == systems.keys()
    assert "9.60 first, 0.57 repeated" in pages["compare.html"]


def test_features_and_times_can_be_downloaded(untimed):
    timed(untimed, "nornicdb", {"steps_3": (0.57, 0.55, 0.6)}, first=9.6)
    pages = site(untimed)[0]
    checklist, systems, _ = load_survey(untimed)
    features = list(csv.DictReader(io.StringIO(pages["features.csv"])))
    assert len(features) == len(systems) * (len(checklist.features) + 4)
    assert {"system", "feature", "value", "note", "source", "tested"} <= features[0].keys()
    [time] = csv.DictReader(io.StringIO(pages["timings.csv"]))
    assert time["system"] == "nornicdb" and time["workload"] == "steps_3"
    assert (time["first"], time["time"], time["lowest"]) == ("9.6", "0.57", "0.55")
    assert 'href="features.csv"' in pages["method.html"]
    assert 'href="timings.csv"' in pages["method.html"]


def test_only_described_systems_are_on_the_architecture_page(copy):
    page = site(copy)[0]["architecture.html"]
    described = {s.id for s in load_survey(copy)[1] if s.architecture.storage}
    assert (
        set(re.findall(r'<th scope="row"><a href="systems/(\w+)\.html">', page))
        == described
        == {s.id for s in load_survey(copy)[1]}
    )


def test_architecture_answers_are_shown_as_written(copy):
    pages = site(copy)[0]
    for system in load_survey(copy)[1]:
        for _, item in system.architecture:
            text = str(escape("Unknown" if item.value == "unknown" else item.value))
            for page in ("architecture.html", f"systems/{system.id}.html", "compare.html"):
                assert f">{text}<" in pages[page], (page, text)
                assert f'class="value {text}' not in pages[page]


def test_the_download_has_a_line_for_every_workload_of_every_timed_system(copy):
    lines = list(csv.DictReader(io.StringIO(site(copy)[0]["timings.csv"])))
    found = {}
    for line in lines:
        assert bool(line["time"]) == (line["result"] == "timed"), line
        assert bool(line["reason"]) == (line["result"] != "timed"), line
        found.setdefault((line["graph"], line["system"]), []).append(line["workload"])
    for (graph, system), workloads in found.items():
        about = json.loads((copy / "data/bench" / f"{system}.json").read_text())
        writes = 6 if about["sync"] == "option" else 3
        # Each of four numbers of clients with both ways to write, and five kinds of vector search.
        # About the real network, 27 questions for reading, and nine for writing in both ways.
        ways = 2 if about["sync"] == "option" else 1
        expected = {"clients": 4 * ways, "vectors": 1 + 5, "pokec": 1 + 27 + 9 * ways}
        count = expected.get(graph, 7 + writes)
        assert len(set(workloads)) == len(workloads) == count, (graph, system)
    for size in ("small", "medium"):
        timed = {path.stem for path in (copy / "data/times" / size).glob("*.json")}
        versions = {id: json.loads((copy / f"data/bench/{id}.json").read_text()) for id in timed}
        shown = {system for graph, system in found if graph == size}
        assert shown == {
            id
            for id in timed
            if json.loads((copy / f"data/times/{size}/{id}.json").read_text())["version"]
            == versions[id]["version"]
        }


def test_the_summary_counts_what_the_survey_says(untimed):
    systems = load_survey(untimed)[1]
    page = site(untimed, "one")[0]["index.html"]
    summary = page.split('<div class="findings">')[1].split("</div>")[0]

    def count(feature, *values):
        return sum(system.features[feature].value in values for system in systems)

    cypher = count("opencypher", "yes", "partial")
    assert f"<h3>{cypher} of {len(systems)} run Cypher queries</h3>" in summary
    assert f"<h3>{count('vector_index', 'yes')} of {len(systems)} have a vector index" in summary
    assert "Ten times the data" not in summary  # nothing has been timed on both graphs
    for size, factor in (("small", 1), ("medium", 3)):
        for system, time in (("neo4j", 1), ("kuzu", 2), ("falkordb", 3)):
            times = {id: (time * factor,) * 3 for id in ("load", "lookup", "steps_3", "aggregate")}
            timed(untimed, system, times, size=size)
    page = site(untimed)[0]["index.html"]
    assert "makes a lookup 3.0 times as long" in page and "middle one of 3 systems" in page


def test_links_to_a_part_of_a_page_lead_somewhere(copy):
    pages = site(copy)[0]
    for name in ("index.html", "method.html", "compare.html"):
        for page, part in re.findall(r'href="([^":#?]*)#([^"]+)"', pages[name]):
            assert f'id="{part}"' in pages[page or name], (name, page, part)


@pytest.mark.skipif(not CHROME, reason="Chrome is not installed")
def test_how_they_work_opens_with_one_question(copy):
    site(copy)
    command = [CHROME, "--headless=new", "--disable-gpu", "--no-first-run"]
    command += [f"--user-data-dir={copy / 'chrome'}", "--virtual-time-budget=5000", "--dump-dom"]
    page = (copy / "site" / "works.html").as_uri()
    done = subprocess.run([*command, page], capture_output=True, text=True, timeout=60)
    tabs = re.findall(r'<button[^>]*role="tab"[^>]*>', done.stdout)
    assert [tab.count('aria-selected="true"') for tab in tabs] == [1, 0, 0, 0]
    scenes = re.findall(r'<section class="scene[^>]*>', done.stdout)
    assert [" hidden" in scene for scene in scenes] == [False, True, True, True]
