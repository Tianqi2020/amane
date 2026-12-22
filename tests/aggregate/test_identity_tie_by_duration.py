"""(fork) 没有权威站、各群站数打平时按文件片长定 (用户: 同号的几部片按文件片长从网上挑, 容差内最接近的优先); 旧 NFO 证人标记的去依据写法."""

import itertools
from typing import Any

import pytest

from amane.aggregate.identity import (
    FileWitness,
    build_views,
    is_nfo_tainted_mark,
    is_nfo_witness_mark,
    judge_sites,
    view_dims,
    without_nfo_witness,
)
from amane.crawlers.models import FileDuration, MediaMetadata
from tests.aggregate.moon_data import NUMBER

RIGHT = ("人間の牧場のような物語その二", ["甲野花", "乙野花"], "2019-02-22")
WRONG = ("愛しのお嬢さんを呼んだらやってきた奥さま", ["丙野花"], "2018-08-01")


def _film(kind: tuple[str, list[str], str], runtime: int | None) -> MediaMetadata:
    title, actors, release = kind
    return MediaMetadata.model_validate(
        {"number": NUMBER, "title": title, "actors": actors, "runtime": runtime, "release": release}
    )


def _witness(minutes: float | None) -> FileWitness:
    return FileWitness(file_duration=FileDuration(minutes * 60, 10.0, 5.0) if minutes else None)


@pytest.mark.parametrize(
    ("right", "wrong", "file_minutes", "settled"),
    [
        (144, 120, 143.6, True),  # 27ID-009: 一个站与文件吻合, 另一个差 24 分 (没到「差很远」)
        (120, 129, 120.5, True),  # 两边都在容差里: 差不到 3 分且另一边明显更远, 取最接近的
        (125, 129, 126.0, False),  # 两边都在容差里、远近分不开: 不定
        (130, 128, 142.8, False),  # 一边刚好在容差内、另一边刚好在容差外: 差距几乎一样, 不当依据
        (144, None, 143.6, False),  # 另一边没有片长: 没法比
        (144, 120, 200.0, False),  # 谁都对不上文件 (文件可能是截断 / 特典版)
        (144, 120, None, False),  # 没有文件时长
    ],
)
def test_one_against_one_is_settled_by_the_file_duration(
    right: int, wrong: int | None, file_minutes: float | None, settled: bool
) -> None:
    results = {"javdb": _film(WRONG, wrong), "javbus": _film(RIGHT, right)}
    for order in itertools.permutations(results):  # 路由第一站受保护也不例外: 结论与站点顺序无关
        j = judge_sites(build_views([(s, results[s]) for s in order]), order[0], _witness(file_minutes))
        assert j.settled is settled, order
        if settled:
            assert j.main == ("javbus",) and set(j.excluded) == {"javdb"} and not j.disputed, order
            assert j.excluded["javdb"].basis == "file_duration" and not j.excluded["javdb"].needs_review
            assert j.excluded["javdb"].conflicts_with == ["javbus"]
        else:
            assert j.excluded == {} and j.disputed, order


def test_two_against_two_is_settled_by_the_file_duration_and_others_follow_the_winner() -> None:
    results = {
        "javdb": _film(WRONG, 120),
        "avbase": _film(WRONG, 120),
        "javbus": _film(RIGHT, 144),
        "javlibrary": _film(RIGHT, 143),
        "jav321": _film(("また別の人が出ている別の作品のお話です", ["丁野花"], "2010-01-01"), None),
    }
    for order in (tuple(results), tuple(results)[::-1]):
        j = judge_sites(build_views([(s, results[s]) for s in order]), order[0], _witness(143.6))
        assert set(j.main) == {"javbus", "javlibrary"}, order
        assert set(j.excluded) == {"javdb", "avbase", "jav321"}, order


def test_a_site_released_by_the_user_is_not_excluded_by_the_tie_break() -> None:
    """用户放行过 (「是网上那部」) 且内容没变的站: 用户本人的判断优先, 不按片长排除."""
    views = build_views([("javdb", _film(WRONG, 120)), ("javbus", _film(RIGHT, 144))])
    witness = FileWitness(file_duration=FileDuration(143.6 * 60, 10.0, 5.0), released={"javdb": view_dims(views[0])})
    j = judge_sites(views, "javdb", witness)
    assert j.excluded == {} and not j.settled


@pytest.mark.parametrize(
    ("mark", "voided", "tainted", "conflicts"),
    [
        ({"basis": "file_witness", "conflicts_with": ["file_witness"]}, True, True, []),
        ({"conflicts_with": ["file_witness"]}, True, True, []),
        # 还有网上的站: 站与站之间的冲突仍在, 不作废, 只去掉旧 NFO 这个依据 (27ID-009 的 javdb)
        ({"conflicts_with": ["javbus", "file_witness"]}, False, True, ["javbus"]),
        ({"conflicts_with": ["javbus"]}, False, False, ["javbus"]),
        ({"basis": "user_witness", "conflicts_with": ["file_witness"]}, False, False, []),
    ],
)
def test_nfo_witness_is_dropped_from_a_mark_without_losing_the_web_sites(
    mark: dict[str, Any], voided: bool, tainted: bool, conflicts: list[str]
) -> None:
    full = {
        "state": "excluded",
        "dimensions": ["date"],
        **mark,
        "main_sites": list(mark["conflicts_with"]),
        "comparisons": {site: {"agree": [], "conflict": ["date"]} for site in mark["conflicts_with"]},
    }
    assert is_nfo_witness_mark(full) is voided and is_nfo_tainted_mark(full) is tainted
    clean = without_nfo_witness(full)
    assert clean["conflicts_with"] == conflicts and clean["main_sites"] == conflicts
    assert list(clean["comparisons"]) == conflicts
    assert clean["state"] == "excluded" and clean["dimensions"] == ["date"]
    assert full["conflicts_with"] == mark["conflicts_with"]  # 不改原标记
    if conflicts:
        assert not is_nfo_tainted_mark(clean)
