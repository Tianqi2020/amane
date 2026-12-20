"""(fork) 系列清单的筛选维度: 画面形态按标题【VR】标记现算, 来源网站按一览记录, 多选与默认显示."""

from enum import StrEnum

import pytest

from amane.crawlers.series_facets import (
    WorkFormat,
    WorkSource,
    auto,
    chosen,
    format_counts,
    shown,
    source_counts,
    work_format,
    work_sources,
)

FLAT, VR = WorkFormat.FLAT, WorkFormat.VR
DMM, MGS = WorkSource.DMM, WorkSource.MGSTAGE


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
    ("listed_on", "expected"),
    [
        ({"dmm": True}, {DMM}),
        ({"dmm": False, "mgstage": True}, {DMM, MGS}),  # 已下架的网站也算出现过
        ({"mgstage": False}, {MGS}),
        ({"fanza": True, "mgstage": True}, {MGS}),  # 认不得的键忽略
        ({"fanza": True}, {DMM}),
        ({}, {DMM}),  # 迁移前的旧行都来自 DMM
        (None, {DMM}),
    ],
)
def test_work_sources(listed_on: dict[str, bool] | None, expected: set[WorkSource]) -> None:
    assert work_sources(listed_on) == frozenset(expected)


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
    ("listings", "expected"),
    [
        ([{"dmm": True}, {"dmm": True, "mgstage": True}, {"mgstage": False}], {DMM: 2, MGS: 2}),  # 两站都有的两边都算
        ([{"mgstage": True}], {MGS: 1}),
        ([None], {DMM: 1}),
        ([], {}),
    ],
)
def test_source_counts(listings: list[dict[str, bool] | None], expected: dict[WorkSource, int]) -> None:
    assert source_counts(listings) == expected


@pytest.mark.parametrize(
    ("kinds", "stored", "counts", "picked", "result"),
    [
        (WorkFormat, None, {FLAT: 3, VR: 2}, None, {FLAT}),
        (WorkFormat, None, {FLAT: 1, VR: 4}, None, {VR}),  # 没选过: 部数多的一项
        (WorkFormat, None, {FLAT: 2, VR: 2}, None, {FLAT}),  # 并列取枚举里靠前的
        (WorkFormat, None, {}, None, {FLAT}),  # 还没有作品
        (WorkFormat, [], {FLAT: 1, VR: 4}, None, {VR}),
        (WorkFormat, ["vr"], {FLAT: 3, VR: 2}, {VR}, {VR}),
        (WorkFormat, ["2d", "vr"], {FLAT: 3, VR: 2}, {FLAT, VR}, {FLAT, VR}),
        (WorkFormat, ["vr", "2d"], {FLAT: 3}, {FLAT}, {FLAT}),  # 选的 VR 已不在清单里: 只留仍有的
        (WorkFormat, ["vr"], {FLAT: 3}, None, {FLAT}),  # 选的都不在清单里: 回到现算
        (WorkFormat, ["3d", "vr"], {FLAT: 1, VR: 1}, {VR}, {VR}),  # 认不得的旧值忽略
        (WorkFormat, ["3d"], {FLAT: 1, VR: 2}, None, {VR}),
        (WorkSource, None, {DMM: 10, MGS: 30}, None, {MGS}),
        (WorkSource, None, {DMM: 5, MGS: 5}, None, {DMM}),
        (WorkSource, None, {MGS: 1}, None, {MGS}),
        (WorkSource, ["mgstage"], {DMM: 30, MGS: 10}, {MGS}, {MGS}),
        (WorkSource, ["dmm", "mgstage"], {DMM: 30}, {DMM}, {DMM}),
        (WorkSource, ["vr"], {DMM: 3}, None, {DMM}),  # 别的维度的值不混进来
    ],
)
def test_chosen_and_shown[E: StrEnum](
    kinds: type[E], stored: list[str] | None, counts: dict[E, int], picked: set[E] | None, result: set[E]
) -> None:
    assert chosen(kinds, stored, counts) == (frozenset(picked) if picked is not None else None)
    assert shown(kinds, stored, counts) == frozenset(result)
    if stored is None:
        assert auto(kinds, counts) == frozenset(result)
