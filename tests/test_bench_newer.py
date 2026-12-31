import pytest

from bench import newer, steady
from bench.run import facts

OLD, NEW = "a" * 64, "b" * 64


def look_up(image):
    assert image == "somebody/server:v1.2.4-slim"
    return NEW


def adapter(image, version="1.2.3"):
    return f'IMAGE = (\n    "{image}"\n    "@sha256:{OLD}"\n)\nversion = "{version}"\n'


def test_the_version_and_the_digest_of_the_image_change():
    found = newer.moved(adapter("somebody/server:v1.2.3-slim"), "1.2.3", "1.2.4", look_up)
    assert found == adapter("somebody/server:v1.2.4-slim", "1.2.4").replace(OLD, NEW)


def test_an_image_with_a_number_of_its_own_is_left_to_a_person():
    with pytest.raises(newer.ByHand, match="of its own"):
        newer.moved(adapter("somebody/server:v0.0.23"), "1.2.3", "1.2.4", look_up)


def test_a_checksum_of_a_file_is_left_to_a_person():
    with pytest.raises(newer.ByHand, match="checksums"):
        newer.moved(f'FILE = "{OLD}"\nversion = "1.2.3"\n', "1.2.3", "1.2.4", look_up)


def test_packages_and_only_whole_versions_change():
    text = '"thing==0.1.0a31", "other==10.1.0", "more==0.1.0.1"\nversion = "0.1.0-alpha.31"\n'
    found = newer.moved(text, "0.1.0-alpha.31", "0.1.0", look_up)
    assert found == '"thing==0.1.0", "other==10.1.0", "more==0.1.0.1"\nversion = "0.1.0"\n'
    kept = '"other==10.1.0", "more==0.1.0.1"'
    assert kept in newer.moved(f'{kept}\nversion = "0.1.0"\n', "0.1.0", "0.2.0", look_up)


@pytest.mark.parametrize("path", sorted(newer.ADAPTERS.glob("[a-z]*.py")), ids=lambda p: p.stem)
def test_every_adapter_can_be_moved_or_says_why_not(path):
    """And if it can, nothing of the old version is left where it says what was measured."""
    old = facts(path.stem)["version"]
    try:
        text = newer.moved(path.read_text(), old, "77.88.99", lambda image: NEW)
    except newer.ByHand:
        return
    compile(text, path, "exec")
    assert old not in text and 'version = "77.88.99"' in text


def times(**values):
    return {"times": {"default": values}}


def test_a_control_that_got_slower_is_noticed():
    old = times(lookup={"median": 1.0}, mixed={"rate": 1000}, load={"seconds": 10})
    slower = times(lookup={"median": 1.3}, mixed={"rate": 800}, load={"seconds": 10})
    found = steady.ratios(slower, old)
    assert found == {"default lookup": 1.3, "default mixed": 1.25, "default load": 1.0}
    assert steady.verdict(found)[0] is False and "25% slower" in steady.verdict(found)[1]
    assert steady.verdict(steady.ratios(old, old))[0] is True
