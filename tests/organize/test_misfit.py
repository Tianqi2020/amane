"""tests for amane.organize.misfit -- 影片放错库的判定."""

import pytest

from amane.enums import LibrarySeriesKind
from amane.organize.misfit import is_misfit, is_series_entry

NONE, SINGLE, SERIES = LibrarySeriesKind.NONE, LibrarySeriesKind.SINGLE, LibrarySeriesKind.SERIES


@pytest.mark.parametrize(
    ("series", "expected"),
    [(None, False), ("", False), ("   ", False), ("　　", False), ("\t\n", False), ("系列", True), (" 系列 ", True)],
)
def test_is_series_entry(series: str | None, expected: bool) -> None:
    assert is_series_entry(series) is expected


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
        # (自定义) 文件夹里的单集片也按单集片算 (用户 12-18 定, 原先豁免).
        (SERIES, None, "(自定义)x/AIAV-001/a.mp4", True),
        (SERIES, None, "（自定义）x/AIAV-001/a.mp4", True),
        (SERIES, None, "S/(自定义)x/a.mp4", True),
        (SERIES, None, "S/自定义/a.mp4", True),
    ],
)
def test_is_misfit(kind: LibrarySeriesKind, series: str | None, rel: str, expected: bool) -> None:
    del rel  # 文件夹不参与判定, 留在用例里说明各种位置结果相同
    assert is_misfit(kind, series) is expected


@pytest.mark.parametrize(
    ("kind", "series", "active", "expected"),
    [
        (SINGLE, "系列", True, True),
        (SINGLE, "系列", False, False),  # 未成系列按单集片算
        (SERIES, "系列", True, False),
        (SERIES, "系列", False, True),  # 系列库里的未成系列片放错库
        (SERIES, None, True, True),
        (NONE, "系列", False, False),
    ],
)
def test_is_misfit_follows_series_activation(
    kind: LibrarySeriesKind, series: str | None, active: bool, expected: bool
) -> None:
    assert is_misfit(kind, series, active=active) is expected


def test_is_series_entry_needs_active_series() -> None:
    assert is_series_entry("系列", active=False) is False
    assert is_series_entry("系列", active=True) is True
    assert is_series_entry(" ", active=True) is False
