"""权威站之间判为不同片: 结果与站点排列顺序无关 (已确认的站作依据; 两个已确认的站冲突时先看片长、再看独立站点组数、仍打平才存疑)."""

import itertools

import pytest

from amane.aggregate.identity import FileWitness, Judgement, build_views, judge_sites
from amane.crawlers.models import MediaMetadata
from tests.aggregate.moon_data import NUMBER, file_duration

ALPHA = ("作品アルファのタイトルがここに入ります", "女優アルファ", "2021-05-05")
BETA = ("全く別の作品ベータのタイトルです", "別の女優ベータ", "2019-01-01")


def _film(kind: tuple[str, str, str], runtime: int) -> MediaMetadata:
    title, actor, release = kind
    return MediaMetadata.model_validate(
        {"number": NUMBER, "title": title, "actors": [actor], "runtime": runtime, "release": release}
    )


def _judge(results: dict[str, MediaMetadata], minutes: float, order: tuple[str, ...]) -> Judgement:
    views = build_views([(site, results[site]) for site in order])
    return judge_sites(views, witness=FileWitness(file_duration=file_duration(minutes)))


def _all_orders(results: dict[str, MediaMetadata]) -> list[tuple[str, ...]]:
    """正序、倒序和几种交错的排列."""
    sites = tuple(results)
    orders = {sites, sites[::-1], sites[1:] + sites[:1], sites[2:] + sites[:2]}
    return sorted(orders)


def _outcome(j: Judgement) -> tuple[frozenset[str], frozenset[str], bool, frozenset[tuple[str, str]]]:
    return (
        frozenset(j.main),
        frozenset(j.excluded),
        j.settled,
        frozenset((s, e.basis) for s, e in j.excluded.items()),
    )


def test_proven_r18dev_beats_unproven_dmm_whatever_the_order() -> None:
    """dmm 是另一部同号片 (片长与文件不吻合), r18dev 与三个聚合站是对的那部: dmm 排除, 排在哪都一样 (OKS 一类)."""
    results = {
        "dmm": _film(BETA, 125),
        "r18dev": _film(ALPHA, 93),
        "javbus": _film(ALPHA, 93),
        "javdb": _film(ALPHA, 93),
        "javlibrary": _film(ALPHA, 93),
    }
    outcomes = set()
    for order in _all_orders(results):
        j = _judge(results, 93.4, order)
        assert set(j.excluded) == {"dmm"}, order
        assert j.excluded["dmm"].basis == "confirmed_anchor" and not j.excluded["dmm"].needs_review
        assert j.settled and "dmm" not in j.main
        outcomes.add(_outcome(j))
    assert len(outcomes) == 1


def test_two_proven_authorities_in_different_groups_anchor_together() -> None:
    """dmm 与 mgstage 是两组数据且都吻合、彼此一致; r18dev 是另一部片: 排除 r18dev (不要求已确认的站同一组)."""
    results = {
        "dmm": _film(ALPHA, 120),
        "mgstage": _film(ALPHA, 120),
        "r18dev": _film(BETA, 90),
    }
    outcomes = set()
    for order in itertools.permutations(results):
        j = _judge(results, 120, order)
        assert set(j.excluded) == {"r18dev"} and j.excluded["r18dev"].basis == "confirmed_anchor", order
        assert j.settled and set(j.main) == {"dmm", "mgstage"}
        outcomes.add(_outcome(j))
    assert len(outcomes) == 1


def test_proven_conflict_goes_to_the_clearly_closer_runtime() -> None:
    """两个已确认的权威站互相冲突: 片长明显更接近文件的一边胜出, 另一边排除 (依据 duration_closer)."""
    results = {
        "dmm": _film(BETA, 114),
        "mgstage": _film(ALPHA, 120),
        "javbus": _film(BETA, 114),
        "javdb": _film(BETA, 114),
    }
    outcomes = set()
    for order in itertools.permutations(results):
        j = _judge(results, 120, order)
        assert "dmm" in j.excluded and j.excluded["dmm"].basis == "duration_closer", order
        assert "mgstage" not in j.excluded and "mgstage" in j.main
        outcomes.add(_outcome(j))
    assert len(outcomes) == 1


def test_proven_conflict_with_equal_runtime_goes_to_the_group_majority() -> None:
    """片长分不出: 与它判同片的独立站点组数严格多的一边胜出 (dmm 与 r18dev 同组只算一票)."""
    results = {
        "dmm": _film(ALPHA, 120),
        "r18dev": _film(ALPHA, 120),
        "mgstage": _film(BETA, 119),
        "javbus": _film(BETA, 119),
        "javdb": _film(BETA, 119),
    }
    outcomes = set()
    for order in _all_orders(results):
        j = _judge(results, 119.5, order)
        assert set(j.excluded) == {"dmm", "r18dev"}, order
        assert all(e.basis == "group_majority" for e in j.excluded.values())
        outcomes.add(_outcome(j))
    assert len(outcomes) == 1


def test_proven_conflict_that_stays_tied_is_only_disputed() -> None:
    """片长分不出、独立站点组数又相同: 不排除任何站, 整批不定 (存疑待审), 顺序不影响结论."""
    results = {
        "dmm": _film(ALPHA, 120),
        "mgstage": _film(BETA, 119),
        "javbus": _film(ALPHA, 120),
        "javdb": _film(BETA, 119),
    }
    for order in itertools.permutations(results):
        j = _judge(results, 119.5, order)
        assert j.excluded == {} and j.main == () and not j.settled, order
        assert j.disputed, order


@pytest.mark.parametrize("minutes", [None])
def test_without_file_duration_nothing_is_confirmed_so_nothing_is_excluded(minutes: None) -> None:
    """没有文件时长就没有已确认的站: 权威站冲突只记存疑 (旧行为)."""
    results = {"dmm": _film(ALPHA, 120), "r18dev": _film(BETA, 90), "mgstage": _film(BETA, 90)}
    for order in _all_orders(results):
        j = judge_sites(build_views([(s, results[s]) for s in order]), witness=FileWitness())
        assert j.excluded == {} and not j.settled
