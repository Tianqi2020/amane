"""权威站之间判为不同片: 结果与站点排列顺序无关 (已确认的站作依据; 两个已确认的站冲突时先看片长、再看独立站点组数、仍打平才存疑)."""

import itertools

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


def test_without_file_duration_the_official_alone_against_all_other_groups_is_excluded() -> None:
    """没有文件时长就没有已确认的站: 官方一家对其余全部独立站点组 (>= 2 组) 时按多数裁决, 排在哪都一样 (依据 group_majority)."""
    results = {"dmm": _film(ALPHA, 120), "r18dev": _film(BETA, 90), "mgstage": _film(BETA, 90)}
    outcomes = set()
    for order in _all_orders(results):
        j = judge_sites(build_views([(s, results[s]) for s in order]), witness=FileWitness())
        assert set(j.excluded) == {"dmm"} and j.excluded["dmm"].basis == "group_majority", order
        assert "dmm" not in j.main
        outcomes.add(_outcome(j))
    assert len(outcomes) == 1


def test_without_file_duration_a_tie_between_groups_is_only_disputed() -> None:
    """没有文件时长、两边独立站点组数一样 (一家对一家 / 二对二): 不排除, 只记存疑."""
    results = {"dmm": _film(ALPHA, 120), "mgstage": _film(BETA, 90)}
    for order in _all_orders(results):
        j = judge_sites(build_views([(s, results[s]) for s in order]), witness=FileWitness())
        assert j.excluded == {} and not j.settled and j.disputed, order
    tied = {
        "dmm": _film(ALPHA, 120),
        "javbus": _film(ALPHA, 120),
        "mgstage": _film(BETA, 90),
        "javdb": _film(BETA, 90),
    }
    for order in _all_orders(tied):
        j = judge_sites(build_views([(s, tied[s]) for s in order]), witness=FileWitness())
        assert j.excluded == {} and not j.settled, order


def _wrong_group_case(with_wrong_site: bool) -> dict[str, MediaMetadata]:
    """本片组 (dmm / javlibrary, 没有演员) 与错片组 (avbase, 另一年的老片); javbus 没有日期, 写的是老片的演员与片名."""
    old = ("指令素人娘をレズへと覚醒せよ", "老片女優", "2004-05-26")

    def right(runtime: int) -> MediaMetadata:
        return MediaMetadata.model_validate(
            {"number": NUMBER, "title": "働く女の制服を白濁精子で汚した", "runtime": runtime, "release": "2018-10-12"}
        )

    out = {
        "dmm": right(130),
        "javlibrary": right(130),
        "javbus": MediaMetadata.model_validate(
            {"number": NUMBER, "title": old[0], "actors": [old[1]], "runtime": 120, "release": None}
        ),
    }
    if with_wrong_site:
        out["avbase"] = _film(old, 120)
    return out


def test_site_without_a_date_that_sides_with_the_excluded_wrong_group_is_excluded() -> None:
    """没有日期的站: 与已排除的错片组一致、与本片组冲突 (只剩片名一项, 日期比不了) => 也排除 (basis wrong_group)."""
    results = _wrong_group_case(True)
    outcomes = set()
    for order in _all_orders(results):
        j = judge_sites(
            build_views([(s, results[s]) for s in order]), witness=FileWitness(file_duration=file_duration(130))
        )
        assert set(j.excluded) == {"avbase", "javbus"}, order
        assert j.excluded["javbus"].basis == "wrong_group" and not j.excluded["javbus"].needs_review
        assert set(j.main) == {"dmm", "javlibrary"}
        outcomes.add(_outcome(j))
    assert len(outcomes) == 1


def test_wrong_group_sites_without_file_duration_are_only_disputed_under_a_single_anchor() -> None:
    """单锚 (只有 dmm 一组权威站)、没有文件时长: 扎堆的两个站 (avbase 与 javbus 同一片) 不排除, 都转存疑 (锚可能自己认错了)."""
    results = _wrong_group_case(True)
    for order in _all_orders(results):
        j = judge_sites(build_views([(s, results[s]) for s in order]), witness=FileWitness())
        assert j.excluded == {}, order
        assert {"avbase", "javbus"} <= set(j.disputed), order
        assert not j.settled


def test_site_without_a_date_is_kept_when_no_wrong_group_was_excluded() -> None:
    """没有被排除的错片组可对照时, 没有日期、与本片组只有一项冲突的站照旧只是比不出 (不排除)."""
    results = _wrong_group_case(False)
    j = judge_sites(build_views(list(results.items())), witness=FileWitness())
    assert "javbus" not in j.excluded


def test_dated_site_is_not_touched_by_the_wrong_group_rule() -> None:
    """有日期的站走原来的判定 (日期一致就不会因为跟错片组一致被排除)."""
    results = _wrong_group_case(True)
    results["javbus"] = results["javbus"].model_copy(update={"release": "2018-10-10"})
    j = judge_sites(build_views(list(results.items())), witness=FileWitness())
    assert "javbus" not in j.excluded


def test_wrong_group_formed_by_the_file_duration_screen_also_takes_the_dateless_site() -> None:
    """错片组 (r18dev) 是被文件时长排掉的, 站级核对里没有它: 没有日期的 javbus 与它一致、与本片组冲突 => 同样排除."""
    results = _wrong_group_case(False)
    results["r18dev"] = _film(("指令素人娘をレズへと覚醒せよ", "老片女優", "2004-05-26"), 120)
    for order in _all_orders(results):
        j = judge_sites(
            build_views([(s, results[s]) for s in order]), witness=FileWitness(file_duration=file_duration(132.5))
        )
        assert set(j.excluded) == {"r18dev", "javbus"}, order
        assert j.excluded["javbus"].basis == "wrong_group"
