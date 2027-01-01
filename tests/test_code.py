import shutil

import pytest

from graphsurvey import code
from graphsurvey.models import CodeRules


@pytest.mark.skipif(not shutil.which("scc"), reason="scc is not installed")
def test_blood_is_counted_although_scc_does_not_know_it(tmp_path):
    (tmp_path / "graph.blood").write_text("// a comment\nfn main() {\n}\n\n")
    (tmp_path / "graph_test.blood").write_text("fn check() {}\n")
    files = sorted(code.list_files(tmp_path, CodeRules()))
    assert [file[:3] for file in files] == [
        ("graph.blood", "Blood", 2),
        ("graph_test.blood", "Blood", 1),
    ]
    found = code.count(files, CodeRules())
    assert found["lines"]["product"] == 2 and found["lines"]["support"] == 1


@pytest.mark.skipif(not shutil.which("scc"), reason="scc is not installed")
def test_a_system_can_say_which_language_an_ending_means(tmp_path):
    (tmp_path / "graph.pl").write_text("% a comment\nknows(ana, ben).\n")
    rules = CodeRules(languages={"*.pl": "Prolog"})
    [file] = code.list_files(tmp_path, rules)
    assert (file.language, file.lines, file.comments) == ("Prolog", 1, 1)
    [file] = code.list_files(tmp_path, CodeRules())
    assert file.language == "Perl"


@pytest.mark.parametrize(
    ("path", "category"),
    [
        ("core/src/vm/tests_morsel.rs", "support"),
        ("core/src/operator_cov_tests_b.rs", "support"),
        ("core/src/graph/testkit.rs", "support"),
        ("core/src/index_lifecycle_testing/contracts.rs", "support"),
        ("community/kernel-test-utils/src/main/Stub.java", "support"),
        ("src/bin/ldbc_bench.rs", "support"),
        ("website/search.js", "support"),
        ("core/src/algorithms/shortest_path.rs", "product"),
        ("core/src/latest/contest.rs", "product"),
        ("core/src/sample/reservoir.rs", "product"),
        ("core/src/workbench.rs", "product"),
    ],
)
def test_tests_and_tools_are_told_from_own_code(path, category):
    assert code.categorize(path, CodeRules()) == category
