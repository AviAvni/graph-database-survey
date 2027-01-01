import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent


@pytest.fixture
def copy_of_survey(tmp_path):
    for name in ("data", "logos", "systems", "templates", "works"):
        shutil.copytree(ROOT / name, tmp_path / name)
    shutil.copy(ROOT / "features.yaml", tmp_path)
    for kept in (tmp_path / "data/editions").glob("*.json"):
        kept.unlink()  # the tests make their own, and each month adds a real one
    return tmp_path
