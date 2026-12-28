"""测试 amane.aggregate.identity: 站级身份核对 (纯函数). 取值取自开发版库里 MIDV-023 / FNS-004 / STARS-710 的各站快照."""

import pytest

from amane.aggregate.identity import (
    AUTHORITATIVE_SITES,
    NO_PROTECTED_SITE,
    Dimension,
    Relation,
    build_views,
    compare_views,
    disc_date_relaxed,
    judge_new_sites,
    judge_sites,
    protected_first_site,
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
        # 权威来源 (dmm / r18dev / official) 定主群: 聚合站被确定排除, 即使路由第一的 javbus 也不进审核.
        assert not bus.needs_review
        assert judgement.disputed == {}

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

    def test_single_authority_with_two_aggregators_agreeing_on_another_film_only_disputes(self) -> None:
        """情形 A: 一个权威站作锚、两个聚合站彼此同一片却与它不同: 更可能是锚认错, 不排除, 只记存疑."""
        results = midv023()
        wrong = results["javbus"]
        judgement = judge_sites(_views({"javdb": wrong, "javbus": wrong, "dmm": results["dmm"]}))
        assert judgement.excluded == {}
        assert set(judgement.disputed) == {"javdb", "javbus"}
        assert not judgement.settled

    def test_two_confirming_authorities_exclude_the_aggregators_on_the_wrong_film(self) -> None:
        """dmm 与 official 属不同站点组, 能互相印证: 即使两个聚合站彼此同一片也被确定排除."""
        results = midv023()
        wrong = results["javbus"]
        judgement = judge_sites(
            _views({"javdb": wrong, "javbus": wrong, "dmm": results["dmm"], "official": results["official"]})
        )
        assert judgement.main == ("dmm", "official")
        assert set(judgement.excluded) == {"javdb", "javbus"}
        assert judgement.disputed == {}

    def test_dmm_and_r18dev_count_as_one_group_so_the_single_anchor_guard_stays(self) -> None:
        """dmm 与 r18dev 数据同源 (一组): 不算两个互证的权威站, 两个聚合站扎堆在另一部片上时只记存疑 (MOON-003)."""
        results = midv023()
        wrong = results["javbus"]
        judgement = judge_sites(
            _views({"javdb": wrong, "javbus": wrong, "dmm": results["dmm"], "r18dev": results["r18dev:jp"]})
        )
        assert judgement.excluded == {}
        assert set(judgement.disputed) == {"javdb", "javbus"}
        assert not judgement.settled

    def test_mirror_authorities_alone_still_anchor_a_single_aggregator(self) -> None:
        results = midv023()
        judgement = judge_sites(
            _views({"javbus": results["javbus"], "dmm": results["dmm"], "r18dev": results["r18dev:jp"]})
        )
        assert judgement.main == ("dmm", "r18dev")
        assert set(judgement.excluded) == {"javbus"}

    def test_authoritative_site_not_first_survives_when_first_result_is_an_aggregator(self) -> None:
        """情形 B: dmm 无结果, javbus 认成另一部片, r18dev 正确且不是第一个有结果的站: 排除的是 javbus."""
        results = midv023()
        judgement = judge_sites(_views({"javbus": results["javbus"], "r18dev": results["r18dev:jp"]}))
        assert judgement.main == ("r18dev",)
        assert set(judgement.excluded) == {"javbus"}

    def test_single_authority_and_two_same_aggregators_on_the_wrong_film_only_disputes(self) -> None:
        results = midv023()
        wrong = results["javbus"]
        judgement = judge_sites(_views({"javbus": wrong, "javlibrary": wrong, "r18dev": results["r18dev:jp"]}))
        assert judgement.excluded == {}
        assert set(judgement.disputed) == {"javbus", "javlibrary"}

    def test_d2pass_family_sites_vote_like_aggregators(self) -> None:
        """1pondo / pacopacomama 同号常是不同的片, 不算权威: 1pondo + javdb 同一片 => 排除 pacopacomama, 不记权威争议."""
        results = midv023()
        judgement = judge_sites(
            _views({"1pondo": results["dmm"], "pacopacomama": results["javbus"], "javdb": results["dmm"]})
        )
        assert judgement.main == ("1pondo", "javdb")
        assert set(judgement.excluded) == {"pacopacomama"}
        assert judgement.disputed == {}
        assert not {"1pondo", "pacopacomama", "muramura"} & AUTHORITATIVE_SITES

    def test_unconfirmed_authorities_do_not_anchor_aggregators(self) -> None:
        """dmm 只有日期、mgstage 与 javbus 同一部错片、javdb 正确: 权威站之间比不出结论, javdb 不被排除."""
        results = midv023()
        wrong = results["javbus"]
        dmm_date_only = _meta("MIDV-023", release="2022-01-04")
        judgement = judge_sites(
            _views({"dmm": dmm_date_only, "mgstage": wrong, "javbus": wrong, "javdb": results["dmm"]})
        )
        assert judgement.excluded == {}
        assert "javdb" not in judgement.disputed

    def test_authorities_disagreeing_without_file_evidence_go_to_the_group_majority(self) -> None:
        """没有文件时长: 官方一家对其余全部独立站点组 (dmm 与 javdb 两组同一片) => 按多数排除官方 (group_majority), 不再只记存疑."""
        results = midv023()
        judgement = judge_sites(_views({"dmm": results["dmm"], "official": results["javbus"], "javdb": results["dmm"]}))
        assert set(judgement.excluded) == {"official"}
        assert judgement.excluded["official"].basis == "group_majority"
        assert judgement.disputed == {} and judgement.settled

    def test_authorities_disagreeing_with_equal_groups_stay_disputed(self) -> None:
        """没有文件时长、两边独立站点组数一样: 不排除, 记存疑."""
        results = midv023()
        judgement = judge_sites(_views({"dmm": results["dmm"], "official": results["javbus"]}))
        assert judgement.excluded == {}
        assert set(judgement.disputed) == {"official"}
        assert judgement.disputed["official"].needs_review
        assert not judgement.settled

    def test_aggregator_that_only_conflicts_with_aggregators_is_not_excluded_under_authority(self) -> None:
        """有权威锚时至少要与一个权威成员判为不同片: 与权威比不出结论的聚合站保留."""
        results = fns004()
        results["mystery"] = _meta("FNS-004", runtime=124)
        assert "mystery" not in judge_sites(_views(results)).excluded

    def test_without_authority_a_tie_excludes_nothing(self) -> None:
        results = midv023()
        judgement = judge_sites(_views({"javdb": results["dmm"], "javbus": results["javbus"]}))
        assert judgement.excluded == {}
        assert set(judgement.disputed) == {"javbus"}
        assert judgement.disputed["javbus"].needs_review

    def test_without_authority_strict_majority_excludes_the_minority(self) -> None:
        results = midv023()
        right = results["dmm"]
        judgement = judge_sites(_views({"javdb": right, "javlibrary": right, "javbus": results["javbus"]}))
        assert judgement.main == ("javdb", "javlibrary")
        assert set(judgement.excluded) == {"javbus"}

    def test_without_authority_never_excludes_the_route_first_site(self) -> None:
        results = midv023()
        right = results["dmm"]
        judgement = judge_sites(_views({"javbus": results["javbus"], "javdb": right, "javlibrary": right}))
        assert judgement.excluded == {}
        assert set(judgement.disputed) == {"javbus"}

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
        excluded, disputed, _, _ = judge_new_sites(_views({"javbus": results["javbus"]}), main_views, first_site="dmm")
        assert set(excluded) == {"javbus"}
        assert disputed == {}

    def test_new_site_that_agrees_is_kept(self) -> None:
        results = fns004()
        main_views = _views({k: v for k, v in results.items() if k in ("dmm", "mgstage")})
        excluded, disputed, _, _ = judge_new_sites(_views({"javbus": results["javbus"]}), main_views, "dmm")
        assert (excluded, disputed) == ({}, {})

    def test_without_authority_anchor_single_main_site_only_disputes(self) -> None:
        results = midv023()
        excluded, disputed, _, _ = judge_new_sites(
            _views({"javbus": results["javbus"]}), _views({"javdb": results["dmm"]}), first_site="javdb"
        )
        assert excluded == {}
        assert set(disputed) == {"javbus"}

    def test_authoritative_new_site_is_never_excluded(self) -> None:
        results = midv023()
        excluded, disputed, _, _ = judge_new_sites(
            _views({"official": results["javbus"]}), _views({"dmm": results["dmm"], "javdb": results["dmm"]}), "dmm"
        )
        assert excluded == {}
        assert set(disputed) == {"official"}


class TestMultiLanguageNodes:
    def test_actors_union_and_kana_title_across_language_nodes(self) -> None:
        zh = _meta("X-1", title="中文翻译的标题 不含假名", actors=["Takahashi Shoko"], runtime=123)
        jp = _meta("X-1", title=MIDV_DMM_TITLE, actors=["高橋しょう子"], runtime=123)
        [view] = build_views([("r18dev", zh), ("r18dev", jp)])
        assert view.title_text == MIDV_DMM_TITLE
        assert view.title_comparable
        assert len(view.actors) == 2

    def test_romaji_zh_node_does_not_cause_conflict_with_kanji_site(self) -> None:
        zh = _meta("X-1", title="中文翻译的标题", actors=["Takahashi Shoko"], release="2022-01-04", runtime=123)
        jp = _meta("X-1", title=MIDV_DMM_TITLE, actors=["高橋しょう子"], release="2022-01-04", runtime=123)
        other_site = _meta("X-1", title=MIDV_DMM_TITLE, actors=["高橋しょう子"], release="2022-01-04", runtime=123)
        views = build_views([("r18dev", zh), ("dmm", other_site), ("r18dev", jp)])
        judgement = judge_sites(views)
        assert judgement.excluded == {} and judgement.disputed == {}


@pytest.mark.parametrize(
    ("sites", "prefix_routed", "expected"),
    [
        # 有权威来源: 取其中路由最靠前的.
        (["faleno", "javdb", "dmm"], {"faleno"}, "dmm"),
        # 没有权威来源: 跳过前缀路由站与同格式撞号站.
        (["1pondo", "pacopacomama", "javdb", "javbus"], set(), "javdb"),
        (["faleno", "javlibrary"], {"faleno"}, "javlibrary"),
        # 都没有: 不保护.
        (["1pondo", "pacopacomama", "muramura"], set(), NO_PROTECTED_SITE),
        (["faleno", "dahlia"], {"faleno", "dahlia"}, NO_PROTECTED_SITE),
    ],
)
def test_protected_first_site(sites: list[str], prefix_routed: set[str], expected: str) -> None:
    views = build_views([(site, _meta("X-1", title="标题")) for site in sites])
    assert protected_first_site(views, lambda site: site in prefix_routed) == expected


def test_authority_with_three_agreeing_dimensions_and_one_conflict_is_corroborated() -> None:
    """权威站与锚比出 UNSURE 但多维度印证足够 (三项一致、至多一项冲突): 进主群, 不降级也不转身份待审; 只有两项一致又冲突的仍降级."""
    from amane.aggregate.identity import PairComparison, corroborated

    D = Dimension
    assert corroborated(PairComparison("a", "b", (D.DATE, D.RUNTIME, D.TITLE), (D.ACTORS,)))
    assert corroborated(PairComparison("a", "b", (D.ACTORS, D.DATE), (D.RUNTIME,)))
    assert not corroborated(PairComparison("a", "b", (D.DATE, D.RUNTIME), (D.ACTORS,)))  # 撞尾号的另一部片
    assert not corroborated(PairComparison("a", "b", (D.DATE, D.RUNTIME, D.TITLE), (D.ACTORS, D.MAKER)))


@pytest.mark.parametrize(
    ("disc", "stream", "conflict"),
    [
        # (fork, Q297, VDD-002) 只有 DVD 发售日对只有配信日, DVD 更早: 日期记中性
        ({"release_physical": "2006-07-05"}, {"release_digital": "2007-03-21"}, False),
        # 反过来 (实体日晚于配信日) 照记冲突
        ({"release_physical": "2008-07-05"}, {"release_digital": "2007-03-21"}, True),
        # 站点没声明种类的 release 不算实体发售日
        ({"release": "2006-07-05"}, {"release_digital": "2007-03-21"}, True),
        # 实体日与配信日同一天的站不算「只有配信日」
        ({"release_physical": "2006-07-05"}, {"release_digital": "2007-03-21", "release_physical": "2007-03-21"}, True),
    ],
)
def test_disc_date_before_streaming_date_is_neutral(
    disc: dict[str, str], stream: dict[str, str], conflict: bool
) -> None:
    views = build_views([("dmm", _meta("VDD-002", **disc)), ("r18dev", _meta("VDD-002", **stream))])
    for a, b in (views, views[::-1]):
        assert (Dimension.DATE in compare_views(a, b).conflict) is conflict
        assert Dimension.DATE not in compare_views(a, b).agree


def test_reused_number_from_another_maker_keeps_the_date_conflict() -> None:
    """(BUG-023) 旧片只有 DVD 发售日、新片只有配信日、片商不同: 是同号复用的另一部片, 日期照记冲突, 仍判不同片."""
    old = _meta("VDD-002", release_physical="2006-07-05", studio="ヴィ", runtime=90)
    new = _meta("VDD-002", release_digital="2019-03-21", studio="ムーディーズ", runtime=180)
    views = build_views([("dmm", old), ("r18dev", new)])
    for a, b in (views, views[::-1]):
        pair = compare_views(a, b)
        assert Dimension.DATE in pair.conflict
        assert pair.relation is Relation.DIFFERENT
    assert not disc_date_relaxed(views)
