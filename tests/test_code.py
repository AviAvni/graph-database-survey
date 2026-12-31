import shutil

import pytest

from graphsurvey import code
from graphsurvey.models import CodeRules


@pytest.mark.skipif(not shutil.which("scc"), reason="scc is not installed")
def test_blood_is_counted_although_scc_does_not_know_it(tmp_path):
    (tmp_path / "graph.blood").write_text("// a comment\nfn main() {\n}\n\n")
    (tmp_path / "graph_test.blood").write_text("fn check() {}\n")
    files = sorted(code.list_files(tmp_path))
    assert [file[:3] for file in files] == [
        ("graph.blood", "Blood", 2),
        ("graph_test.blood", "Blood", 1),
    ]
    found = code.count(files, CodeRules())
    assert found["lines"]["product"] == 2 and found["lines"]["support"] == 1
