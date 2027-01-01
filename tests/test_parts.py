"""The pages about many clients and about vector search, with made-up times."""

import json
import shutil

import pytest

from graphsurvey.parts import full_name
from graphsurvey.report import build
from graphsurvey.validate import load_survey


def keep(root, part, system, times, **more):
    about = json.loads((root / "data/bench" / f"{system}.json").read_text())
    folder = root / "data/times" / part
    folder.mkdir(parents=True, exist_ok=True)
    kept = {"version": about["version"], "size": "medium", "measured": "2027-01-02",
            "processor": "AMD", "cpus": 4, "passes": 10, "times": times}  # fmt: skip
    (folder / f"{system}.json").write_text(json.dumps(kept | more))


def rate(value):
    return {"rate": value, "median": 1.0, "high": 4.0, "from": value * 0.98, "to": value * 1.02}


def search(value, **more):
    return {"median": value, "high": value * 2, "width": 30, "found": 0.957, "default_width": 10,
            "default_found": 0.82, "from": value, "to": value * 1.05} | more  # fmt: skip


@pytest.fixture
def pages(copy_of_survey):
    root = copy_of_survey
    for part in ("clients", "vectors", "pokec"):  # only the times made up here
        shutil.rmtree(root / "data/times" / part, ignore_errors=True)
    rates = {f"clients_{count}": rate(1000 * count) for count in (1, 4, 16)}
    keep(root, "clients", "neo4j", {"default": rates}, limited={"default": {"clients_64": 9}})
    late = {"status": "error", "detail": "Error: too many clients", "passes": 10}
    keep(root, "clients", "falkordb", {"default": rates, "synced": {"clients_1": rate(777)}},
         failed={"synced": {"clients_64": late}})  # fmt: skip
    keep(root, "clients", "nebulagraph", {}, unsupported={"clients_1": "No transactions.",
         "clients_4": "No transactions."})  # fmt: skip
    late = {"status": "timeout", "detail": "no answer within 1200 seconds", "passes": 10}
    keep(root, "clients", "sparrowdb", {}, failed={"default": {"load": late}})
    load = {"seconds": 30.0, "disk": 10**7, "memory": 10**8, "from": 29.0, "to": 31.0}
    times = {"load": load, "nearest_95": search(0.5), "nearest_99": search(0.7, width=80)}
    keep(root, "vectors", "neo4j", {"default": times}, index="HNSW, the defaults")
    found = {"median": 0.5, "high": 1.0, "first": 0.9, "from": 0.49, "to": 0.52}
    times = {"load": load, "pokec_person": found, "pokec_add_person": found}
    keep(root, "pokec", "neo4j", {"default": times},
         failed={"default": {"pokec_exact_4": late}},
         unsupported={"pokec_any_friend": "No limit."})  # fmt: skip
    keep(root, "pokec", "nornicdb", {"default": times})
    keep(root, "pokec", "falkordb", {"default": times, "synced": {"pokec_add_person": found}})
    checklist, systems, _ = load_survey(root)
    build(root, checklist, systems, root / "site")
    return lambda name: (root / "site" / name).read_text()


def row(html, name):
    return html.split(f">{name}</a>")[1].split("</tr>")[0]


def test_safe_and_unsafe_commits_are_in_different_tables(pages):
    page = pages("timings-clients.html")
    safe, unsafe = page.split('<h2 id="not-synced">')
    safe, unsafe = safe.split('<h2 id="synced">')[1], unsafe.split("<h2")[0]
    assert "Neo4j" in safe and "Neo4j" not in unsafe
    assert ">777<" in row(safe, "FalkorDB") and ">16,000<" in row(unsafe, "FalkorDB")


def test_our_own_limit_and_failures_have_no_number(pages):
    page = pages("timings-clients.html")
    safe = page.split('<h2 id="synced">')[1]
    assert "Our limit" in row(safe, "Neo4j") and "Failed" in row(safe, "FalkorDB")
    assert row(safe, "Neo4j").count("<circle") == 3 and "16.0 times" in row(safe, "Neo4j")
    assert "Too many clients." in page
    assert "Our limit" in pages("systems/neo4j.html")


def test_systems_without_a_line_are_explained_and_not_counted(pages):
    page = pages("timings-clients.html")
    assert "requests per second 2 systems answer" in page
    assert "1 client, 4 clients: No transactions." in page.split("What is not supported")[1]
    assert "too slow in 10 of 10 passes" in page.split("What failed")[1].split("SparrowDB")[1]
    assert "No transactions." in pages("systems/nebulagraph.html")
    assert "nebulagraph,server" in pages("timings.csv").split("No transactions.")[0]


def test_searches_show_their_quality_and_what_the_default_finds(pages):
    page = pages("timings-vectors.html")
    assert "95.7%" in page.split('<h2 id="nearest_95">')[1].split("</section>")[0]
    widths = row(page.split('<h2 id="width">')[1], "Neo4j")
    assert "HNSW, the defaults" in widths and "82.0%" in widths and ">80<" in widths


def test_questions_about_a_real_network_have_columns(pages):
    page = pages("timings-pokec.html")
    people = row(page.split('<h2 id="finding-people">')[1], "Neo4j")
    assert ">0.50<" in people and "Not supported" in people and "0.90 the first time" in people
    assert "Too slow" in row(page.split('<h2 id="exactly-this-many-steps">')[1], "Neo4j")
    safe = page.split('<h2 id="adding-every-commit-synced-to-disk">')[1].split("<h2")[0]
    unsafe = page.split('<h2 id="adding-commits-not-synced">')[1].split("<h2")[0]
    assert "Neo4j" in safe and "FalkorDB" in safe
    assert "Neo4j" not in unsafe and "FalkorDB" in unsafe
    assert "No limit." in page.split("What is not supported")[1]
    failed = page.split("What failed")[1]
    assert "Exactly 4 steps:" in failed
    assert "36 kinds of questions" in page and "works on FalkorDB" in page


def test_a_system_that_keeps_its_answers_shows_the_first_time(pages):
    page = pages("timings-pokec.html")
    people = row(page.split('<h2 id="finding-people">')[1], "NornicDB")
    assert ">0.90<" in people and ">0.50<" not in people and "Asked again, 0.50" in people
    unsafe = page.split('<h2 id="adding-commits-not-synced">')[1].split("<h2")[0]
    assert ">0.50<" in row(unsafe, "NornicDB")
    assert "keeps the answer" in page.split("<h2")[0]


def test_every_round_is_in_the_menu_and_in_the_downloads(pages):
    for name in ("timings.html", "timings-clients.html", "timings-vectors.html"):
        assert "timings-clients.html" in pages(name) and "timings-vectors.html" in pages(name)
    lines = pages("timings.csv").splitlines()
    assert any(x.startswith("clients,neo4j") and "limited by our clients" in x for x in lines)
    assert any(x.startswith("vectors,neo4j") and "nearest_99" in x for x in lines)


def test_every_question_about_the_real_network_has_a_name_of_its_own(copy_of_survey):
    questions = json.loads((copy_of_survey / "data/more_workloads.json").read_text())["pokec"]
    names = [full_name(question) for question in questions]
    assert len(set(names)) == len(names) == 36
    assert {"Exactly 4 steps, adults", "Adding an empty node", "Changing one person"} <= set(names)
