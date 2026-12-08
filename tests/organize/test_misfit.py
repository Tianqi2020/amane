"""tests for amane.organize.misfit -- 影片放错库的判定."""

from pathlib import Path

import pytest

from amane.enums import LibrarySeriesKind
from amane.organize.misfit import in_exempt_folder, is_misfit, is_series_entry

NONE, SINGLE, SERIES = LibrarySeriesKind.NONE, LibrarySeriesKind.SINGLE, LibrarySeriesKind.SERIES


@pytest.mark.parametrize(
    ("series", "expected"),
    [(None, False), ("", False), ("   ", False), ("　　", False), ("\t\n", False), ("系列", True), (" 系列 ", True)],
)
def test_is_series_entry(series: str | None, expected: bool) -> None:
    assert is_series_entry(series) is expected


@pytest.mark.parametrize(
    ("rel", "expected"),
    [
        ("(自定义)合集/AIAV-001/a.mp4", True),
        ("（自定义）合集/AIAV-001/a.mp4", True),
        ("系列/(自定义)合集/a.mp4", True),
        ("系列/AIAV-001/(自定义)x/a.mp4", True),
        ("系列/AIAV-001/a.mp4", False),
        ("a.mp4", False),
        ("(自定义)a.mp4", False),
        ("自定义/a.mp4", False),
        ("x(自定义)/a.mp4", False),
        ("(自定义/a.mp4", False),
    ],
)
def test_in_exempt_folder(tmp_path: Path, rel: str, expected: bool) -> None:
    assert in_exempt_folder(tmp_path / "lib" / rel, tmp_path / "lib") is expected


def test_exempt_folder_above_library_root_does_not_count(tmp_path: Path) -> None:
    root = tmp_path / "(自定义)上层" / "lib"
    assert in_exempt_folder(root / "AIAV-001" / "a.mp4", root) is False
    assert in_exempt_folder(tmp_path / "other" / "(自定义)x" / "a.mp4", root) is False


@pytest.mark.parametrize(
    ("kind", "series", "rel", "expected"),
    [
        (NONE, "系列", "S/a.mp4", False),
        (NONE, None, "a.mp4", False),
        (SINGLE, "系列", "a.mp4", True),
        (SINGLE, " 系列 ", "a.mp4", True),
        (SINGLE, None, "a.mp4", False),
        (SINGLE, "", "a.mp4", False),
        (SINGLE, "　", "a.mp4", False),
        # 单集库没有豁免: 文件夹名与判定无关.
        (SINGLE, "系列", "(自定义)x/a.mp4", True),
        (SERIES, None, "S/AIAV-001/a.mp4", True),
        (SERIES, "", "S/AIAV-001/a.mp4", True),
        (SERIES, "　", "S/AIAV-001/a.mp4", True),
        (SERIES, "系列", "S/AIAV-001/a.mp4", False),
        (SERIES, None, "(自定义)x/AIAV-001/a.mp4", False),
        (SERIES, None, "（自定义）x/AIAV-001/a.mp4", False),
        (SERIES, None, "S/(自定义)x/a.mp4", False),
        (SERIES, None, "S/自定义/a.mp4", True),
    ],
)
def test_is_misfit(tmp_path: Path, kind: LibrarySeriesKind, series: str | None, rel: str, expected: bool) -> None:
    root = tmp_path / "lib"
    assert is_misfit(kind, series, root / rel, root) is expected
