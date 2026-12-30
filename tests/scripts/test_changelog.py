import pytest

from scripts.changelog import ChangelogError, extract_section

LOG = "# Log\n\n## Unreleased\n\n- next\n\n## v1.1.0-rc.2\n\n- rc2\n\n## v1.0.0\n\n- one\n\n## v0.9.0\n"


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("v1.0.0", "- one"),
        ("v1.1.0-rc2", "- rc2"),
        ("1.1.0rc2", "- rc2"),
        ("v1.1.0-rc.2", "- rc2"),
        ("v1.0.0-rc1", "- one"),
        ("v2.0.0-rc1", "- next"),
    ],
)
def test_extract_picks_section(version: str, expected: str) -> None:
    assert expected in extract_section(LOG, version)


def test_prerelease_without_any_section_gets_placeholder() -> None:
    assert extract_section("# Log\n", "v2.0.0-rc1").startswith("## v2.0.0-rc1\n")


@pytest.mark.parametrize("version", ["v2.0.0", "v0.9.0", "v1.1.0"])
def test_stable_release_requires_its_section(version: str) -> None:
    with pytest.raises(ChangelogError):
        extract_section(LOG, version)
