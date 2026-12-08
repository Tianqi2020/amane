"""tests for amane.organize.target_library -- 去向库的模板改写与取名."""

import pytest

from amane.enums import LibrarySeriesKind
from amane.organize.target_library import (
    misfit_name_suffix,
    opposite_kind,
    rewrite_video_template,
    unique_library_name,
)

NONE, SINGLE, SERIES = LibrarySeriesKind.NONE, LibrarySeriesKind.SINGLE, LibrarySeriesKind.SERIES


@pytest.mark.parametrize(
    ("template", "layout", "expected"),
    [
        ("{series}/{number}/{number}.{ext}", SINGLE, "{number}/{number}.{ext}"),
        ("{series|=未分类}/{number}/{number}.{ext}", SINGLE, "{number}/{number}.{ext}"),
        ("{series|A=甲|B=乙}/{number}.{ext}", SINGLE, "{number}.{ext}"),
        ("{studio}/{number}/{number}.{ext}", SINGLE, "{studio}/{number}/{number}.{ext}"),
        ("{studio}/{series}/{number}.{ext}", SINGLE, "{studio}/{series}/{number}.{ext}"),
        ("{series}", SINGLE, "{series}"),
        ("{series}/{number}/{number}.{ext}", SERIES, "{series}/{number}/{number}.{ext}"),
        ("{series|=未分类}/{number}.{ext}", SERIES, "{series|=未分类}/{number}.{ext}"),
        ("{studio}/{number}/{number}.{ext}", SERIES, "{series}/{studio}/{number}/{number}.{ext}"),
        ("{number}.{ext}", SERIES, "{series}/{number}.{ext}"),
        ("{series}", SERIES, "{series}/{series}"),
        ("{studio}/{number}.{ext}", NONE, "{studio}/{number}.{ext}"),
        ("{series}/{number}.{ext}", NONE, "{series}/{number}.{ext}"),
        ("", SINGLE, ""),
        ("", SERIES, ""),
        ("", NONE, ""),
    ],
)
def test_rewrite_video_template(template: str, layout: LibrarySeriesKind, expected: str) -> None:
    assert rewrite_video_template(template, layout) == expected


def test_rewrite_is_idempotent() -> None:
    once = rewrite_video_template("{studio}/{number}.{ext}", SERIES)
    assert rewrite_video_template(once, SERIES) == once
    assert rewrite_video_template(rewrite_video_template(once, SINGLE), SINGLE) == "{studio}/{number}.{ext}"


@pytest.mark.parametrize(
    ("kind", "opposite", "suffix"),
    [(SINGLE, SERIES, "-待移入系列"), (SERIES, SINGLE, "-待移入单集"), (NONE, NONE, "-待移入系列")],
)
def test_misfit_kind_and_suffix(kind: LibrarySeriesKind, opposite: LibrarySeriesKind, suffix: str) -> None:
    assert opposite_kind(kind) is opposite
    assert misfit_name_suffix(kind) == suffix


@pytest.mark.parametrize(
    ("taken", "expected"),
    [
        (set(), "库-已整理"),
        ({"库-已整理"}, "库-已整理 2"),
        ({"库-已整理", "库-已整理 2"}, "库-已整理 3"),
        ({"库-已整理 2"}, "库-已整理"),
    ],
)
def test_unique_library_name(taken: set[str], expected: str) -> None:
    assert unique_library_name("库-已整理", taken) == expected
