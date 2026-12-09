"""测试 amane.aggregate.identity: 站级身份核对 (纯函数). 取值取自开发版库里 MIDV-023 / FNS-004 / STARS-710 的各站快照."""

import pytest

from amane.aggregate.identity import (
    Dimension,
    Relation,
    build_views,
    compare_views,
    judge_new_sites,
    judge_sites,
)
from amane.crawlers.models import MediaMetadata

MIDV_DMM_TITLE = "媚薬漬け監禁拘束潮吹きアクメ 愛する妹のために…絶倫オヤジの激ピストンをいつでも受け入れる即ズボ身代わり肉便器 高橋しょう子"
MIDV_OFFICIAL_TITLE = "愛する妹のために…絶倫オヤジの激ピストンをいつでも受け入れる即ズボ身代わり肉便器"
FNS_TITLE = "深夜残業中に行列ができるOL中出し肉便器高慢経理を社員総出で孕ませ編 藤井蘭々"


def _meta(number: str, **kw: object) -> MediaMetadata:
    return MediaMetadata(number=number, **kw)  # type: ignore[arg-type]


def midv023() -> dict[str, MediaMetadata]:
    """路由顺序: javbus 在前, 与真实库里「链首站认错片」的情形一致."""
    n = "MIDV-023"
    return {
        "javbus": _meta(
            n,
            title="MIDV-023 Angel Kiss ビアンたちの愛情物語8",
            release="2010-02-18",
            runtime=89,
            actors=["星空ありす", "優美あい", "ミュウ（夏目ミュウ、春川リサ、夏目衣織）"],
            series="AngelKissビアンたちの愛情物語",
        ),
        "javlibrary": _meta(
            n,
            title="MIDV-023 Angel Kiss ビアンたちの愛情物語8",
            release="2007-09-26",
            release_physical="2007-09-26",
            runtime=90,
            actors=["ミュウ", "優美あい", "星空ありす"],
        ),
        "dmm": _meta(
            n,
            title=MIDV_DMM_TITLE,
            release="2022-01-04",
            release_physical="2022-01-04",
            release_digital="2021-12-31",
            runtime=123,
            actors=["高橋しょう子"],
        ),
        "r18dev:zh_cn": _meta(
            n,
            title=MIDV_DMM_TITLE,
            release="2022-01-04",
            release_physical="2022-01-04",
            release_digital="2022-01-04",
            runtime=123,
            actors=["高橋しょう子"],
        ),
        "r18dev:jp": _meta(
            n,
            title=MIDV_DMM_TITLE,
            release="2022-01-04",
            release_physical="2022-01-04",
            release_digital="2022-01-04",
            runtime=123,
            actors=["高橋しょう子"],
        ),
        "official": _meta(
            n,
            title=MIDV_OFFICIAL_TITLE,
            release="2022-01-04",
            release_physical="2022-01-04",
            runtime=120,
            actors=["高橋しょう子"],
        ),
    }


def fns004() -> dict[str, MediaMetadata]:
    n = "FNS-004"
    return {
        "dmm": _meta(
            n,
            title=FNS_TITLE,
            release="2025-04-24",
            release_physical="2025-04-24",
            release_digital="2025-04-24",
            runtime=124,
            actors=["藤井蘭々"],
        ),
        "r18dev:zh_cn": _meta(
            n, title=FNS_TITLE, release="2025-04-24", release_physical="2025-04-24", runtime=120, actors=["藤井蘭々"]
        ),
        "mgstage": _meta(
            n,
            title=FNS_TITLE,
            release="2025-04-24",
            release_physical="2025-04-24",
            release_digital="2025-04-23",
            runtime=120,
            actors=["藤井蘭々"],
        ),
        "javlibrary": _meta(
            n,
            title="FNS-004 AV起業塾 ニートの僕がAVで起業 脱○ハーブでイキまくる黒人乱入セックス 『白目剥くまでガン突きファッ",
            release="2013-02-11",
            release_physical="2013-02-11",
            runtime=97,
            actors=["飯田せいこ"],
        ),
        "javbus": _meta(
            n,
            title="FNS-004 " + FNS_TITLE,
            release="2025-04-24",
            runtime=125,
            actors=["藤井蘭々"],
        ),
    }


def _views(results: dict[str, MediaMetadata]):
    """key 可带语言后缀 (``r18dev:zh_cn``); 站名取冒号前, 顺序即路由顺序."""
    return build_views([(key.split(":")[0], meta) for key, meta in results.items()])


class TestCompareViews:
    @pytest.mark.parametrize(
        ("desc", "a", "b", "agree", "conflict", "relation"),
        [
            (
                "DVD 与配信日相差几周不算冲突, 其余一致",
                {"release_physical": "2022-12-08", "release_digital": "2022-11-29", "runtime": 135},
                {"release": "2022-12-29", "runtime": 135},
                {Dimension.DATE, Dimension.RUNTIME},
                set(),
                Relation.SAME,
            ),
            (
                "日期所有组合都差半年以上 + 时长差很多 = 不同片",
                {"release": "2022-01-04", "runtime": 123},
                {"release": "2010-02-18", "runtime": 89},
                set(),
                {Dimension.DATE, Dimension.RUNTIME},
                Relation.DIFFERENT,
            ),
            (
                "日期差 60~180 天为中性, 只有一项一致 = 不确定",
                {"release": "2022-01-01", "runtime": 100},
                {"release": "2022-05-01", "runtime": 102},
                {Dimension.RUNTIME},
                set(),
                Relation.UNSURE,
            ),
            (
                "有一项冲突时即使两项一致也只算不确定",
                {"release": "2007-09-26", "runtime": 90, "actors": ["ミュウ"]},
                {"release": "2010-02-18", "runtime": 89, "actors": ["ミュウ（夏目ミュウ）"]},
                {Dimension.RUNTIME, Dimension.ACTORS},
                {Dimension.DATE},
                Relation.UNSURE,
            ),
            (
                "时长容差取 10 分钟与 10% 的较大者",
                {"runtime": 200},
                {"runtime": 180},
                {Dimension.RUNTIME},
                set(),
                Relation.UNSURE,
            ),
            (
                "缺值不计",
                {"title": None},
                {"runtime": 100},
                set(),
                set(),
                Relation.UNSURE,
            ),
        ],
    )
    def test_pair(self, desc, a, b, agree, conflict, relation) -> None:
        views = build_views([("a", _meta("X-1", **a)), ("b", _meta("X-1", **b))])
        pair = compare_views(views[0], views[1])
        assert set(pair.agree) == agree, desc
        assert set(pair.conflict) == conflict, desc
        assert pair.relation is relation, desc

    def test_bracket_alias_actor_matches_plain_name(self) -> None:
        a = _meta("X-1", actors=["ミュウ（夏目ミュウ、春川リサ）"])
        b = _meta("X-1", actors=["ミュウ"])
        views = build_views([("a", a), ("b", b)])
        assert compare_views(views[0], views[1]).agree == (Dimension.ACTORS,)

    def test_actors_disjoint_is_conflict(self) -> None:
        views = build_views([("a", _meta("X-1", actors=["藤井蘭々"])), ("b", _meta("X-1", actors=["飯田せいこ"]))])
        assert compare_views(views[0], views[1]).conflict == (Dimension.ACTORS,)

    def test_chinese_title_not_compared(self) -> None:
        a = _meta("X-1", title="MIDV-023 高桥所有的完全不同的中文标题文字很长很长")
        b = _meta("X-1", title="媚薬漬け監禁拘束潮吹きアクメ 愛する妹のために")
        views = build_views([("javdb", a), ("dmm", b)])
        pair = compare_views(views[0], views[1])
        assert Dimension.TITLE not in pair.agree
        assert Dimension.TITLE not in pair.conflict

    def test_title_number_prefix_and_trailing_actor_stripped(self) -> None:
        a = _meta("FNS-004", title="FNS-004 " + FNS_TITLE, actors=["藤井蘭々"])
        b = _meta("FNS-004", title=FNS_TITLE.removesuffix(" 藤井蘭々"), actors=["藤井蘭々"])
        views = build_views([("javbus", a), ("dmm", b)])
        assert Dimension.TITLE in compare_views(views[0], views[1]).agree

    def test_title_containment_agrees(self) -> None:
        a = _meta("MIDV-023", title=MIDV_DMM_TITLE, actors=["高橋しょう子"])
        b = _meta("MIDV-023", title=MIDV_OFFICIAL_TITLE)
        views = build_views([("dmm", a), ("official", b)])
        assert Dimension.TITLE in compare_views(views[0], views[1]).agree

    def test_different_titles_conflict(self) -> None:
        a = _meta("X-1", title="MIDV-023 Angel Kiss ビアンたちの愛情物語8")
        b = _meta("X-1", title=MIDV_DMM_TITLE)
        views = build_views([("javbus", a), ("dmm", b)])
        assert Dimension.TITLE in compare_views(views[0], views[1]).conflict


class TestJudgeSites:
    def test_midv023_excludes_javbus_and_javlibrary(self) -> None:
        judgement = judge_sites(_views(midv023()))
        assert judgement.main == ("dmm", "r18dev", "official")
        assert set(judgement.excluded) == {"javbus", "javlibrary"}
        bus = judgement.excluded["javbus"]
        assert set(bus.dimensions) == {"date", "runtime", "actors", "title"}
        assert bus.conflicts_with == ["dmm", "r18dev", "official"]
        # 主群 3 站、被排除站各 1 站, 但路由第一的 javbus 被排除, 要人看.
        assert bus.needs_review

    def test_midv023_javlibrary_vs_javbus_alone_is_unsure_not_same(self) -> None:
        # 日期 2007 与 2010 冲突: 两项一致也不算同一片, 因此不会自成一群压过主群.
        views = _views(midv023())
        pair = compare_views(views[0], views[1])
        assert pair.relation is Relation.UNSURE

    def test_fns004_excludes_only_javlibrary(self) -> None:
        judgement = judge_sites(_views(fns004()))
        assert set(judgement.excluded) == {"javlibrary"}
        assert judgement.main == ("dmm", "r18dev", "mgstage", "javbus")
        exclusion = judgement.excluded["javlibrary"]
        assert not exclusion.needs_review
        rows = {row["field"]: row for row in exclusion.differences}
        assert rows["actors"] == {
            "field": "actors",
            "nfo": ["藤井蘭々"],
            "online": ["飯田せいこ"],
            "site": "javlibrary",
        }
        assert rows["release"]["nfo"] == "2025-04-24"
        assert rows["release"]["online"] == "2013-02-11"

    def test_single_site_never_excluded(self) -> None:
        judgement = judge_sites(_views({"javbus": midv023()["javbus"]}))
        assert judgement.excluded == {}
        assert judgement.main == ("javbus",)

    def test_two_conflicting_sites_decided_by_route_order_and_flagged(self) -> None:
        results = midv023()
        judgement = judge_sites(_views({"dmm": results["dmm"], "javbus": results["javbus"]}))
        assert judgement.main == ("dmm",)
        assert set(judgement.excluded) == {"javbus"}
        assert judgement.excluded["javbus"].needs_review

        reversed_ = judge_sites(_views({"javbus": results["javbus"], "dmm": results["dmm"]}))
        assert reversed_.main == ("javbus",)
        assert set(reversed_.excluded) == {"dmm"}

    def test_unsure_site_is_kept(self) -> None:
        results = fns004()
        results["mystery"] = _meta("FNS-004", runtime=124)
        judgement = judge_sites(_views(results))
        assert "mystery" not in judgement.excluded

    def test_r18dev_two_languages_count_as_one_site(self) -> None:
        views = _views(midv023())
        assert [v.site for v in views].count("r18dev") == 1

    def test_local_nfo_does_not_participate(self) -> None:
        results = fns004()
        results["local_nfo"] = _meta("FNS-004", title="全然違う", release="1999-01-01", runtime=10, actors=["蜜美杏"])
        views = _views(results)
        assert "local_nfo" not in [v.site for v in views]
        assert set(judge_sites(views).excluded) == {"javlibrary"}

    def test_none_results_are_skipped(self) -> None:
        views = build_views([("a", None), ("b", _meta("X-1", runtime=100))])
        assert [v.site for v in views] == ["b"]

    def test_stars710_no_exclusion_despite_runtime_gap(self) -> None:
        n = "STARS-710"
        title = "途中入社した会社の出張で中年オジサン上司と温泉旅館で相部屋に…遠距離恋愛中の彼氏がいるのに寝取られSEXにハマってしまい"
        results = {
            "dmm": _meta(
                n, title=title, release="2022-12-08", release_digital="2022-11-29", runtime=138, actors=["浜辺栞帆"]
            ),
            "r18dev:jp": _meta(n, title=title, release="2022-12-08", runtime=135, actors=["浜辺栞帆"]),
            "mgstage": _meta(
                n, title=title, release="2022-12-08", release_digital="2022-12-29", runtime=135, actors=["浜辺栞帆"]
            ),
            "javlibrary": _meta(n, title="STARS-710 " + title, release="2022-12-08", runtime=135, actors=["浜辺栞帆"]),
        }
        assert judge_sites(_views(results)).excluded == {}


class TestJudgeNewSites:
    def test_new_site_compared_against_existing_main_only(self) -> None:
        results = midv023()
        first = {k: v for k, v in results.items() if k in ("dmm", "r18dev:jp", "official")}
        main_views = _views(first)
        new = _views({"javbus": results["javbus"]})
        added = judge_new_sites(new, main_views, first_site="dmm")
        assert set(added) == {"javbus"}
        assert not added["javbus"].needs_review

    def test_new_site_that_agrees_is_kept(self) -> None:
        results = fns004()
        main_views = _views({k: v for k, v in results.items() if k in ("dmm", "mgstage", "javlibrary")})
        base = judge_sites(main_views)
        assert set(base.excluded) == {"javlibrary"}
        added = judge_new_sites(
            _views({"javbus": results["javbus"]}), [v for v in main_views if v.site in base.main], "dmm"
        )
        assert added == {}
