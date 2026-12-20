"""(fork) 系列清单作品的画面形态: 按标题【VR】标记现算, 多选与默认显示."""

import pytest

from amane.crawlers.work_formats import (
    WorkFormat,
    auto_formats,
    chosen_formats,
    format_counts,
    shown_formats,
    work_format,
)

FLAT, VR = WorkFormat.FLAT, WorkFormat.VR


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("【VR】作品名サンプル", VR),
        ("【ＶＲ】作品名サンプル", VR),  # 全角写法 NFKC 后同样认
        ("作品名サンプル [VR] 特別編", VR),
        ("作品名サンプル", FLAT),
        ("VR作品名サンプル", FLAT),  # 不在【】里的 VR 字样不算标记
        ("【VR推奨】作品名サンプル", FLAT),
        ("", FLAT),
        (None, FLAT),
    ],
)
def test_work_format(title: str | None, expected: WorkFormat) -> None:
    assert work_format(title) is expected


@pytest.mark.parametrize(
    ("titles", "expected"),
    [
        (["a", "b", "【VR】c"], {FLAT: 2, VR: 1}),
        (["【VR】a"], {VR: 1}),  # 只列出现过的形态
        ([], {}),
    ],
)
def test_format_counts(titles: list[str | None], expected: dict[WorkFormat, int]) -> None:
    assert format_counts(titles) == expected


@pytest.mark.parametrize(
    ("stored", "counts", "chosen", "shown"),
    [
        (None, {FLAT: 3, VR: 2}, None, {FLAT}),
        (None, {FLAT: 1, VR: 4}, None, {VR}),  # 没选过: 部数多的一种
        (None, {FLAT: 2, VR: 2}, None, {FLAT}),  # 并列取 2D
        (None, {}, None, {FLAT}),  # 还没有作品
        ([], {FLAT: 1, VR: 4}, None, {VR}),
        (["vr"], {FLAT: 3, VR: 2}, {VR}, {VR}),
        (["2d", "vr"], {FLAT: 3, VR: 2}, {FLAT, VR}, {FLAT, VR}),
        (["vr", "2d"], {FLAT: 3}, {FLAT}, {FLAT}),  # 选的 VR 已不在清单里: 只留仍有的
        (["vr"], {FLAT: 3}, None, {FLAT}),  # 选的都不在清单里: 回到现算
        (["3d", "vr"], {FLAT: 1, VR: 1}, {VR}, {VR}),  # 认不得的旧值忽略
        (["3d"], {FLAT: 1, VR: 2}, None, {VR}),
    ],
)
def test_chosen_and_shown_formats(
    stored: list[str] | None,
    counts: dict[WorkFormat, int],
    chosen: set[WorkFormat] | None,
    shown: set[WorkFormat],
) -> None:
    assert chosen_formats(stored, counts) == (frozenset(chosen) if chosen is not None else None)
    assert shown_formats(stored, counts) == frozenset(shown)
    if stored is None:
        assert auto_formats(counts) == frozenset(shown)
