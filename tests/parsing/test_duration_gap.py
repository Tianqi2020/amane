"""文件时长对不上任何站时的细分说明 (``explain_duration_gap``): 只在所有站都「差一点」且方向一致时给出."""

from __future__ import annotations

import pytest

from amane.crawlers.models import FileDuration
from amane.parsing import DurationGap, DurationGapKind, explain_duration_gap, is_far_duration

P, M = 10.0, 5.0  # 默认容差: 10% 与 5 分取大


def _gap(runtimes: list[int | None], minutes: float) -> DurationGap | None:
    return explain_duration_gap(runtimes, minutes * 60.0, percent=P, minutes=M)


def test_all_sites_shorter_than_file_is_likely_extra_with_smallest_gap() -> None:
    # 标称 120 / 118, 文件 135 分: 差 15 / 17, 都超出容差 (12)、没到 far (36): 取最小 15.
    assert _gap([120, 118], 135) == DurationGap(DurationGapKind.LIKELY_EXTRA, 15)


def test_all_sites_longer_than_file_is_likely_trimmed() -> None:
    assert _gap([120, 125], 100) == DurationGap(DurationGapKind.LIKELY_TRIMMED, 20)


@pytest.mark.parametrize(
    ("runtimes", "minutes"),
    [
        ([120, 150], 135),  # 方向不一致 (一个站比文件长, 一个短)
        ([60, 120], 130),  # 60 分的站差 70, 远超 far 阈值 (30 分)
        ([120, 133], 130),  # 133 的站落在容差内: 有站吻合
        ([None, 0], 130),  # 没有站给片长
        ([], 130),
    ],
)
def test_no_note_when_conditions_fail(runtimes: list[int | None], minutes: float) -> None:
    assert _gap(runtimes, minutes) is None


def test_gap_that_rounds_to_zero_minutes_is_not_reported() -> None:
    assert explain_duration_gap([120], 120 * 60.0 + 20, percent=0.0, minutes=0.0) is None
    assert explain_duration_gap([120], 121 * 60.0, percent=0.0, minutes=0.0) == DurationGap(
        DurationGapKind.LIKELY_EXTRA, 1
    )


def test_sites_without_runtime_are_ignored() -> None:
    assert _gap([None, 120], 135) == DurationGap(DurationGapKind.LIKELY_EXTRA, 15)


def test_threshold_follows_tolerance_settings() -> None:
    # 容差放宽到 20 分钟后, 135 对 120 (差 15) 落进容差: 不是「对不上」, 不加说明.
    assert explain_duration_gap([120], 135 * 60.0, percent=10.0, minutes=20.0) is None


def test_far_threshold_is_shared_with_file_duration() -> None:
    fd = FileDuration(seconds=160 * 60.0, tolerance_percent=P, tolerance_minutes=M)
    for runtime in (100, 125, 130, 131):
        assert fd.far_from(runtime) is is_far_duration(runtime, fd.seconds, percent=P, minutes=M)


def test_mgs_title_bonus_minutes_explain_a_longer_file() -> None:
    """(fork) MGS 片名写明 +30 分: 普通版 204 分加特典与 236 分的文件对上."""
    from amane.parsing import bonus_runtime_hits, mgs_bonus_minutes

    bonus = mgs_bonus_minutes("作品名【MGSだけのおまけ映像付き+30分】")
    assert bonus == 30 and mgs_bonus_minutes("作品名") is None
    hits = bonus_runtime_hits({"dmm": 204, "mgstage": 270}, [236 * 60.0], bonus, percent=5.0, minutes=5.0)
    assert hits == {"dmm": 204}
