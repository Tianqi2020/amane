"""演员身份核对的补充规则 (B15 第二路): 性别推断、单一来源处置、虚拟人物、匿名名、官方出演者栏、官方现名、占位日期交叉检验."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from amane.aggregate.actor_identity import (
    Evidence,
    FilmRefs,
    SiteStatus,
    assess_film_overlap,
    build_film_refs,
    resolve_site_results,
)
from amane.aggregate.actor_identity_rules import (
    AUTO_VIRTUAL_SOURCE,
    FEMALE_CAST_EVIDENCE,
    GenderSignals,
    GenderVerdict,
    IdentityRules,
    SourceVerdict,
    decide_virtual_gender,
    infer_gender,
    is_anonymous_name,
    is_virtual_actor_signals,
    is_virtual_work,
    judge_unsettled_source,
)
from amane.aggregate.birthday_precision import KIND_DAY, KIND_MONTH_DAY, PlaceholderEntry
from amane.aggregate.official_cast import FilmOfficialView, decide_official_name, reconcile_official_cast
from amane.aggregate.placeholder_crosscheck import CrossCheckConfig, cross_check_placeholders
from amane.config import ActorScrapingConfig
from amane.crawlers.actor import ActorMetadata
from amane.crawlers.models import FilmActor
from amane.db.repos.actor_identity_evidence import female_cast_site, film_gender_hits
from amane.db.repos.facet_helpers import gender_source_confirmed, gender_source_label
from amane.enums import ActorGender


def _refs(rows: list[tuple[str, str]]) -> FilmRefs:
    return build_film_refs((number, [title], release) for number, title, release in [(*r, "2020-03-01") for r in rows])


# ---------------------------------------------------------------- 性别


def test_gender_dmm_id_official_cast_and_female_only_site_each_decide_female() -> None:
    assert infer_gender(GenderSignals(dmm_actress_ids=("1092207",)))[:2] == (GenderVerdict.FEMALE, "dmm_actress_id")
    assert infer_gender(GenderSignals(official_cast_films=2))[:2] == (GenderVerdict.FEMALE, "official_cast")
    assert infer_gender(GenderSignals(female_only_site="minnano"))[:2] == (
        GenderVerdict.FEMALE,
        "female_only_site:minnano",
    )
    assert infer_gender(GenderSignals())[0] is GenderVerdict.UNDECIDED  # 只是同名、没有作品证据: 不判


def test_javlibrary_cast_is_only_a_reference_never_decides_female() -> None:
    """JL 演员栏只作参考 (用户 12-18): TS 也会列进去, 所以单凭它不判女性; 有变性标记 / TS 类型标签时说明里点明."""
    plain = infer_gender(GenderSignals(javlibrary_films=3))
    assert plain[0] is GenderVerdict.UNDECIDED and plain[1] == "" and "只作参考" in plain[2]
    confirmed = GenderSignals(javlibrary_films=4, flag_level="confirmed")  # 演员甲
    assert infer_gender(confirmed)[0] is GenderVerdict.UNDECIDED
    assert infer_gender(GenderSignals(javlibrary_films=1, flag_level="suspected"))[0] is GenderVerdict.UNDECIDED
    ts = infer_gender(GenderSignals(javlibrary_films=1, ts_genre_films=1))
    assert ts[0] is GenderVerdict.UNDECIDED and "变性" in ts[2]
    assert infer_gender(GenderSignals(javlibrary_films=1, flag_level="name_only"))[0] is GenderVerdict.UNDECIDED
    # 别的证据照样可用: JL 只是多一条参考, 不影响它们 (标记照旧, 由变性规则处理)
    assert infer_gender(GenderSignals(official_cast_films=1, flag_level="confirmed"))[0] is GenderVerdict.FEMALE
    assert infer_gender(GenderSignals(javlibrary_films=2, official_cast_films=1))[:2] == (
        GenderVerdict.FEMALE,
        "official_cast",
    )


def _snapshot(site: str, names: list[str], tags: list[str] | None = None, **extra: object) -> dict[str, object]:
    return {site: {"actors": [{"name": n, "gender": "female"} for n in names], "tags": tags or [], **extra}}


def _cast_of(site: str, name: str, gender: str = "unknown") -> dict[str, Any]:
    return {site: {"actors": [{"name": name, "gender": gender}]}}


def test_film_gender_hits_reads_official_javlibrary_and_ts_tags() -> None:
    rules = IdentityRules()
    names = {"演员甲"}
    raw = {**_snapshot("dmm", ["演员甲"], ["ニューハーフ"]), **_snapshot("javlibrary", ["演员甲", "別の人"])}
    assert film_gender_hits(raw, names, rules) == (True, True, True, False)
    plain = {**_snapshot("javlibrary", ["演员甲"])}
    assert film_gender_hits(plain, names, rules) == (False, True, False, False)
    # 设置里的 TS 类型标签列表决定是否算 TS
    assert film_gender_hits(raw, names, IdentityRules(ts_genres=("无关",)))[2] is False


@pytest.mark.parametrize(
    ("raw", "rules", "expected"),
    [
        (_cast_of("sougouwiki_film", "甲"), IdentityRules(), "sougouwiki_film"),
        (_cast_of("minnano_film", "甲"), IdentityRules(), "minnano_film"),
        (_cast_of("sougouwiki_film", "乙"), IdentityRules(), None),  # 出演栏列的是别人
        (_cast_of("avbase", "甲"), IdentityRules(), None),  # 男女都收的站
        (_cast_of("sougouwiki_film", "甲", "male"), IdentityRules(), None),
        (_cast_of("sougouwiki_film", "甲"), IdentityRules(female_only_sites=frozenset()), None),
        ({"sougouwiki_film": "坏快照"}, IdentityRules(), None),
        ({"sougouwiki_film": {"actors": None}}, IdentityRules(), None),
        ({}, IdentityRules(), None),
        (None, IdentityRules(), None),
    ],
)
def test_female_cast_site_reads_only_female_only_sources(
    raw: dict[str, Any] | None, rules: IdentityRules, expected: str | None
) -> None:
    assert female_cast_site(raw, {"甲"}, rules) == expected


@pytest.mark.parametrize(
    ("signals", "verdict"),
    [
        (GenderSignals(female_cast_site="sougouwiki_film"), GenderVerdict.FEMALE),
        (GenderSignals(female_cast_site="sougouwiki_film", flag_level="name_only"), GenderVerdict.FEMALE),
        (GenderSignals(female_cast_site="sougouwiki_film", flag_level="suspected"), GenderVerdict.UNDECIDED),
        (GenderSignals(female_cast_site="sougouwiki_film", ts_genre_films=1), GenderVerdict.UNDECIDED),
    ],
)
def test_female_only_cast_decides_female_unless_ts_signal(signals: GenderSignals, verdict: GenderVerdict) -> None:
    got, basis, _ = infer_gender(signals)
    assert got is verdict
    assert basis == (FEMALE_CAST_EVIDENCE if verdict is GenderVerdict.FEMALE else "")
    assert not gender_source_confirmed(gender_source_label(FEMALE_CAST_EVIDENCE))  # 影片侧依据, 不算资料站证实


def test_female_only_sites_setting_controls_female_evidence() -> None:
    results = {"minnano": ActorMetadata(name="演员子", film_titles=["作品A"], film_dates={"作品A": "2020-03-01"})}
    refs = _refs([("AAA-001", "作品A")])
    on = resolve_site_results(results, refs, display_name="演员子", order=["minnano"], blind_sites={"minnano"})
    assert on.female_evidence == "minnano"
    off = resolve_site_results(
        results,
        refs,
        display_name="演员子",
        order=["minnano"],
        blind_sites={"minnano"},
        rules=IdentityRules(female_only_sites=frozenset()),
    )
    assert off.female_evidence is None  # 站不在女演员专门站里, 标题加日期对上也不够判性别 (只认番号)


def test_external_female_evidence_unblocks_unchecked_sites() -> None:
    """打破死循环: 性别未知、站点只给资料没有作品佐证 -> 原来整条不用; 有外部女性证据 (DMM 女优编号等) 后按已知女性口径核对."""
    page = {"minnano": ActorMetadata(name="演员己", birthday="1993-11-30", height=160, birthplace="東京都", cup="D")}
    base = resolve_site_results(page, FilmRefs(), display_name="演员己", order=["minnano"], blind_sites={"minnano"})
    assert base.status["minnano"] is SiteStatus.UNCHECKED
    freed = resolve_site_results(
        page,
        FilmRefs(),
        display_name="演员己",
        order=["minnano"],
        blind_sites={"minnano"},
        external_female=("dmm_actress_id", "DMM 女优编号 1"),
    )
    assert freed.status["minnano"] is SiteStatus.ACCEPTED
    assert freed.female_evidence == "dmm_actress_id"


# ---------------------------------------------------------------- 作品证据


def test_av_league_title_plus_release_date_confirms_without_number() -> None:
    """AV-LEAGUE 的作品表没有品番: 标题加发售日对上库里影片 (演员丁 / FKL-122)."""
    title = "【初撮り】就活を機に上京してきたボイストレーナー 声楽科出身の彼女は…あかり・23歳 演员丁"
    meta = ActorMetadata(name="演员丁", film_titles=[title], film_dates={title: "2024-01-09"})
    refs = build_film_refs(
        [("FKL-122", ["【初撮り】就活を機に上京してきたボイストレーナー 声楽科出身の彼女は 演员丁"], "2024-01-09")]
    )
    got = assess_film_overlap(meta, refs)
    assert got.evidence is Evidence.CONFIRMED and got.detail["matched_titles_by_date"]
    shorter = "【初撮り】就活を機に上京してきたボイストレーナー 声楽科出身の彼女は 演员丁"
    other_day = build_film_refs([("FKL-122", [shorter], "2023-05-01")])
    assert assess_film_overlap(meta, other_day).evidence is not Evidence.CONFIRMED  # 发售日不同: 不算


def test_dmm_actress_id_is_work_evidence() -> None:
    meta = ActorMetadata(name="演员戊", provider_ids={"fanza": "1092207"})
    got = assess_film_overlap(meta, FilmRefs(dmm_ids=frozenset({"1092207"})))
    assert got.evidence is Evidence.CONFIRMED and got.detail["dmm_actress_id"] == "1092207"
    assert assess_film_overlap(meta, FilmRefs(dmm_ids=frozenset({"9"}))).evidence is Evidence.NONE


def test_official_conflict_ratio_decides_foreign_and_is_configurable() -> None:
    meta = ActorMetadata(name="X", film_numbers=["ZZZ-001"], films_complete=True)
    refs = build_film_refs([("AAA-001", ["a"], "2020-01-01")])
    conflicting = dataclasses.replace(refs, official_checkable=4, official_conflicts=("C-1", "C-2"))  # 2/4 = 50%
    assert assess_film_overlap(meta, conflicting).evidence is Evidence.FOREIGN
    assert assess_film_overlap(meta, conflicting, IdentityRules(foreign_conflict_ratio=0.5)).evidence is Evidence.NONE
    assert assess_film_overlap(meta, conflicting, IdentityRules(foreign_min_conflicts=3)).evidence is Evidence.NONE
    quiet = assess_film_overlap(meta, refs)  # 零重合本身不算冲突, 不再转待核对
    assert quiet.evidence is Evidence.NONE and not quiet.detail.get("thin_zero_overlap")


@pytest.mark.parametrize(
    ("kwargs", "verdict"),
    [
        ({"listed": 10, "common": 0, "window": 4}, SourceVerdict.REVIEW),
        ({"listed": 0}, SourceVerdict.NO_USE),
        # (fork, 用户 12-18 #9) 占位只看资料: 只有名字没有资料 / 头像 / 作品 -> 不用; 唯一来源有资料或头像、有名字联系、没有别的没锚定页面 -> 采用
        ({"listed": 0, "sole_info_source": True}, SourceVerdict.NO_USE),
        ({"listed": 0, "sole_info_source": True, "has_profile": True}, SourceVerdict.USE),
        ({"listed": 0, "sole_info_source": True, "has_profile": True, "exclusive": False}, SourceVerdict.REVIEW),
        ({"listed": 0, "sole_info_source": True, "has_profile": True, "name_linked": False}, SourceVerdict.REVIEW),
        ({"listed": 0, "sole_info_source": True, "has_profile": True, "placeholder_entry": True}, SourceVerdict.NO_USE),
        ({"listed": 0, "sole_info_source": True, "placeholder_entry": True}, SourceVerdict.NO_USE),
        # (用户 12-27) 单一来源、不是占位、没有冲突就采用: 有作品表即不是占位, 不要求作品对得上、资料多少
        ({"listed": 5, "window": 0, "sole_info_source": True, "has_profile": True}, SourceVerdict.USE),
        ({"listed": 5, "window": 0, "sole_info_source": True}, SourceVerdict.USE),
        ({"listed": 5, "sole_info_source": True, "has_profile": True, "common_name": True}, SourceVerdict.REVIEW),
        (
            {"listed": 5, "sole_info_source": True, "has_profile": True, "common_name": True, "library_empty": True},
            SourceVerdict.USE,
        ),
        ({"listed": 0, "sole_info_source": True, "has_profile": True, "common_name": True}, SourceVerdict.USE),
        ({"listed": 5, "sole_info_source": True, "has_profile": True, "exclusive": False}, SourceVerdict.REVIEW),
        ({"listed": 5, "sole_info_source": True, "has_profile": True, "name_linked": False}, SourceVerdict.REVIEW),
        ({"listed": 5, "sole_info_source": True, "placeholder_entry": True}, SourceVerdict.REVIEW),
        ({"listed": 5, "window": 4, "sole_info_source": True, "has_profile": True}, SourceVerdict.REVIEW),
        ({"listed": 5, "window": 0}, SourceVerdict.REVIEW),
        ({"listed": 5, "common": 2}, SourceVerdict.REVIEW),  # 防御分支: 上游已判 CONFIRMED, 不会走到这里
    ],
)
def test_judge_unsettled_source(kwargs: dict[str, object], verdict: SourceVerdict) -> None:
    base: dict[str, object] = {
        "listed": 0,
        "common": 0,
        "window": 0,
        "sole_info_source": False,
        "placeholder_entry": False,
        "rules": IdentityRules(),
    }
    got, _ = judge_unsettled_source(**{**base, **kwargs})  # type: ignore[arg-type]
    assert got is verdict


def test_no_works_table_page_is_unused_when_other_sources_exist_and_used_when_alone_with_a_profile() -> None:
    other = ActorMetadata(name="演员子", height=160, birthplace="東京都")
    page = ActorMetadata(name="演员庚", aliases=["演员子"], birthday="1995-03-04", image_urls=["https://x/a.jpg"])
    both = resolve_site_results(
        {"avbase": other, "minnano": page}, FilmRefs(), display_name="演员子", order=["avbase", "minnano"]
    )
    assert both.status["minnano"] is SiteStatus.UNUSED and both.unvouched_sites == frozenset()
    alone = resolve_site_results({"minnano": page}, FilmRefs(), display_name="演员子", order=["minnano"])
    # 唯一的信息来源、不是占位 (有资料和头像)、展示名在页面别名里: 采用, 依据记在理由里
    assert alone.status["minnano"] is SiteStatus.ACCEPTED and alone.unvouched_sites == frozenset()
    assert "唯一的信息来源" in alone.reasons["minnano"]


def test_sole_page_with_only_a_name_and_aliases_is_a_placeholder_and_unused() -> None:
    """只有名字和别名、没有资料 / 头像 / 作品的页面是占位 (别名不算资料): 不用, 也不进审核."""
    page = ActorMetadata(name="演员庚", aliases=["演员子"])
    res = resolve_site_results({"minnano": page}, FilmRefs(), display_name="演员子", order=["minnano"])
    assert res.status["minnano"] is SiteStatus.UNUSED and res.unvouched_sites == frozenset()


def test_two_unanchored_pages_do_not_vouch_for_each_other_even_with_profiles() -> None:
    """几个没锚定的页面互相报同一个人不算佐证 (按同一个搜索词搜到的同一个错人): 都不采用, 进审核."""
    pages = {
        "minnano": ActorMetadata(name="演员庚", aliases=["演员子"], birthday="1995-03-04"),
        "avbase": ActorMetadata(name="演员庚", aliases=["演员子"], birthday="1995-03-04"),
    }
    res = resolve_site_results(pages, FilmRefs(), display_name="演员子", order=["minnano", "avbase"])
    assert res.held == ["minnano", "avbase"]


def test_sole_page_without_any_name_link_goes_to_review_not_use() -> None:
    page = ActorMetadata(name="演员庚", birthday="1995-03-04", height=158)
    res = resolve_site_results({"minnano": page}, FilmRefs(), display_name="演员子", order=["minnano"])
    assert res.status["minnano"] is SiteStatus.HELD


_LIBRARY_FILM = [("AAA-001", ["x"], "2020-01-01")]


@pytest.mark.parametrize("birthday", [None, "1995-03-04"], ids=["works-only", "with-birthday"])
def test_sole_page_with_unmatched_works_is_adopted_when_nothing_conflicts(birthday: str | None) -> None:
    """(用户 12-27) 单一来源、不是占位、没有冲突就采用: 不要求作品对得上、信息较全; 依据记在理由里."""
    page = ActorMetadata(name="别名写法", aliases=["演员子"], film_numbers=["ZZZ-009"], birthday=birthday)
    res = resolve_site_results(
        {"minnano": page}, build_film_refs(_LIBRARY_FILM), display_name="演员子", order=["minnano"]
    )
    assert res.status.get("minnano", SiteStatus.ACCEPTED) is SiteStatus.ACCEPTED and res.unvouched_sites == frozenset()
    assert "单一来源采用" in res.reasons["minnano"]


def test_unmatched_works_page_is_not_sole_when_an_adopted_page_has_only_works() -> None:
    """另有已采用的页面 (只有作品表, 没有资料项) 就不是单一来源."""
    pages = {
        "avbase": ActorMetadata(name="演员子", film_numbers=["AAA-001"]),
        "minnano": ActorMetadata(name="别名写法", aliases=["演员子"], film_numbers=["ZZZ-009"], birthday="1995-03-04"),
    }
    res = resolve_site_results(
        pages, build_film_refs(_LIBRARY_FILM), display_name="演员子", order=["avbase", "minnano"]
    )
    assert res.status["minnano"] is SiteStatus.HELD


def test_sole_page_with_unmatched_works_under_a_common_name_stays_in_review() -> None:
    """展示名多人共用 (短假名) 时, 列着这个名字而没有她任何影片的页面可能是另一个人: 仍进审核."""
    page = ActorMetadata(name="别名写法", aliases=["由良かな"], film_numbers=["ZZZ-009"], birthday="1995-03-04")
    res = resolve_site_results(
        {"minnano": page},
        build_film_refs(_LIBRARY_FILM),
        display_name="ゆら",
        order=["minnano"],
        known_names={"由良かな": frozenset()},
    )
    assert res.status["minnano"] is SiteStatus.HELD and "多人共用" in res.reasons["minnano"]


@pytest.mark.parametrize(
    ("alias", "known"),
    [("なつみ", "なつみ"), ("Natsumi", "Natsumi")],
    ids=["short-kana", "romaji"],
)
@pytest.mark.parametrize("works", [[], ["ZZZ-009"]], ids=["no-works", "works"])
def test_sole_page_linked_only_by_a_short_or_romaji_name_is_not_adopted(
    alias: str, known: str, works: list[str]
) -> None:
    """(用户 12-27) 只靠短别名 / 罗马字对上的页面不算对上: 页面主名是别人, 不采用."""
    page = ActorMetadata(name="架空別人", aliases=[alias], film_numbers=works, birthday="1995-03-04")
    res = resolve_site_results(
        {"minnano": page},
        build_film_refs(_LIBRARY_FILM),
        display_name="架空夏海",
        order=["minnano"],
        known_names={known: frozenset()},
    )
    assert res.status["minnano"] is SiteStatus.HELD and "短名或罗马字" in res.reasons["minnano"]


def test_title_only_page_with_no_match_in_window_goes_to_review_not_foreign() -> None:
    """(用户 12-27) 零重合只是不采用: 只给标题的页面对不上也不判不是同一人."""
    library = build_film_refs((f"AAA-{i:03}", [f"題名{i}"], "2020-01-01") for i in range(1, 5))
    page = ActorMetadata(name="架空別人", aliases=["演员子"], film_titles=["別の作品"], films_complete=True)
    res = resolve_site_results({"minnano": page}, library, display_name="演员子", order=["minnano"])
    assert res.status["minnano"] is SiteStatus.HELD and "一部都对不上" in res.reasons["minnano"]


def test_sole_page_that_conflicts_with_official_casts_is_not_adopted() -> None:
    """有冲突 (官方名单冲突超过比例) 的单一来源不采用."""
    page = ActorMetadata(name="别名写法", aliases=["演员子"], film_numbers=["ZZZ-009"], birthday="1995-03-04")
    refs = dataclasses.replace(
        build_film_refs(_LIBRARY_FILM), official_checkable=4, official_conflicts=("C-1", "C-2", "C-3")
    )
    res = resolve_site_results({"minnano": page}, refs, display_name="演员子", order=["minnano"])
    assert res.status["minnano"] is SiteStatus.FOREIGN


def test_unmatched_works_page_is_not_adopted_when_another_source_exists() -> None:
    """多来源的规则不变: 另有别的信息来源时, 作品对不上的页面不采用."""
    pages = {
        "avbase": ActorMetadata(name="演员子", height=160),
        "minnano": ActorMetadata(name="别名写法", aliases=["演员子"], film_numbers=["ZZZ-009"], birthday="1995-03-04"),
    }
    res = resolve_site_results(
        pages, build_film_refs(_LIBRARY_FILM), display_name="演员子", order=["avbase", "minnano"]
    )
    assert res.status["minnano"] is SiteStatus.HELD


def test_single_source_with_one_matching_film_is_adopted_and_reason_recorded() -> None:
    """单一来源: 作品能对上 (哪怕 1 部) 就采用, 不看资料项数, 依据, 依据 (作品重合几部) 记进评估."""
    meta = ActorMetadata(
        name="別名義",  # 页面主名不是展示名: 不靠名字, 靠作品
        film_numbers=["AAA-001", "ZZZ-009"],
        birthday="1995-03-04",
        height=160,
        birthplace="東京都",
        cup="D",
    )
    refs = build_film_refs([("AAA-001", ["x"], "2020-01-01"), ("AAA-002", ["y"], "2020-02-01")])
    got = resolve_site_results({"minnano": meta}, refs, display_name="展示名", order=["minnano"])
    assert got.status.get("minnano", SiteStatus.ACCEPTED) is SiteStatus.ACCEPTED
    assert got.assessments["minnano"].common == 1 and "作品重合" in got.assessments["minnano"].reason
    assert got.votes["birthday"].winner == "1995-03-04"


# ---------------------------------------------------------------- 虚拟人物 / 匿名名


def test_virtual_work_by_genre_maker_and_title_keyword_are_configurable() -> None:
    rules = IdentityRules(virtual_makers=("AIメーカー",))
    assert is_virtual_work(genres=["AI生成"], maker=None, title="x", rules=rules)[0]
    assert is_virtual_work(genres=[], maker="AIメーカー", title="x", rules=rules)[0]
    assert is_virtual_work(genres=[], maker=None, title="【生成AI】新人", rules=rules)[0]
    assert not is_virtual_work(genres=["巨乳"], maker="S1", title="普通の作品", rules=rules)[0]
    # 设置可改: 去掉类型标签与关键词后不再识别
    empty = IdentityRules(virtual_genres=(), virtual_makers=(), virtual_title_keywords=())
    assert not is_virtual_work(genres=["AI生成"], maker="AIメーカー", title="【生成AI】", rules=empty)[0]


def test_virtual_actor_needs_every_film_to_be_ai() -> None:
    assert is_virtual_actor_signals(GenderSignals(films=3, virtual_films=3))
    assert not is_virtual_actor_signals(GenderSignals(films=3, virtual_films=2))
    assert not is_virtual_actor_signals(GenderSignals(films=0, virtual_films=0))


def test_title_keyword_alone_needs_enough_films_to_mark_virtual() -> None:
    """只有一部标题带 AI 字样的合集的女优不会被判成虚拟; 有类型标签 / 片商命中, 或至少 2 部都命中关键词才算 (阈值可配置)."""
    one_compilation = GenderSignals(films=1, virtual_films=1, virtual_strong_films=0)
    assert not is_virtual_actor_signals(one_compilation)
    assert is_virtual_actor_signals(one_compilation, min_keyword_films=1)
    assert is_virtual_actor_signals(GenderSignals(films=2, virtual_films=2, virtual_strong_films=0))
    assert is_virtual_actor_signals(GenderSignals(films=1, virtual_films=1, virtual_strong_films=1))
    assert not is_virtual_actor_signals(GenderSignals(films=3, virtual_films=2, virtual_strong_films=2))
    assert IdentityRules.from_config(ActorScrapingConfig()).virtual_keyword_min_films == 2


def test_film_gender_hits_tells_tag_hits_from_title_keyword_hits() -> None:
    from amane.db.repos.actor_identity_evidence import VIRTUAL_BY_TITLE, VIRTUAL_NONE, VIRTUAL_STRONG

    rules = IdentityRules()
    titled = {"dmm": {"title": "【生成AI】新人コレクション", "tags": []}}
    tagged = {"dmm": {"title": "普通の作品", "tags": ["AI生成"]}}
    plain = {"dmm": {"title": "普通の作品", "tags": ["巨乳"]}}
    assert film_gender_hits(titled, set(), rules)[3] == VIRTUAL_BY_TITLE
    assert film_gender_hits(tagged, set(), rules)[3] == VIRTUAL_STRONG
    assert film_gender_hits(plain, set(), rules)[3] == VIRTUAL_NONE


def test_auto_virtual_is_set_only_from_unknown_rechecked_and_reverted() -> None:
    ai = GenderSignals(films=2, virtual_films=2, virtual_strong_films=2)
    mixed = GenderSignals(films=3, virtual_films=2, virtual_strong_films=2)

    def decide(
        gender: ActorGender, source: str | None, signals: GenderSignals, locked: bool = False
    ) -> ActorGender | None:
        return decide_virtual_gender(gender=gender, gender_source=source, gender_locked=locked, signals=signals)

    assert decide(ActorGender.UNKNOWN, None, ai) is ActorGender.VIRTUAL
    assert decide(ActorGender.FEMALE, "minnano", ai) is None  # 已知性别不改
    assert decide(ActorGender.UNKNOWN, None, ai, locked=True) is None
    # 自动判过的: 之后混进真人作品就回退成未知; 仍全是 AI 不变
    assert decide(ActorGender.VIRTUAL, AUTO_VIRTUAL_SOURCE, mixed) is ActorGender.UNKNOWN
    assert decide(ActorGender.VIRTUAL, AUTO_VIRTUAL_SOURCE, ai) is None
    # 用户手工设的 / 锁定的虚拟不动
    assert decide(ActorGender.VIRTUAL, "manual", mixed) is None
    assert decide(ActorGender.VIRTUAL, AUTO_VIRTUAL_SOURCE, mixed, locked=True) is None


def test_auto_virtual_gender_is_not_confirmed_by_an_actor_site() -> None:
    assert not gender_source_confirmed(AUTO_VIRTUAL_SOURCE)
    assert gender_source_confirmed("minnano") and gender_source_confirmed("manual")


def test_virtual_gender_value_is_kept_in_nfo_actor_list() -> None:
    """NFO 只去掉男演员: 虚拟人物是作品署名的主角, 照写."""
    from amane.media.nfo import actress_names

    names = actress_names(["演员辛", "男優A"], {"演员辛": ActorGender.VIRTUAL, "男優A": ActorGender.MALE})
    assert list(names) == ["演员辛"]


@pytest.mark.parametrize("name", ["N・Yさん", "Aさん", "Ｋさん", "T・Mちゃん"])
def test_anonymous_names(name: str) -> None:
    assert is_anonymous_name(name)


@pytest.mark.parametrize("name", ["さくらさん", "演员壬", "Tiny Lu", "あかり"])
def test_real_names_are_not_anonymous(name: str) -> None:
    assert not is_anonymous_name(name)


def test_anonymous_patterns_setting() -> None:
    assert not is_anonymous_name("N・Yさん", IdentityRules(anonymous_patterns=()))
    assert is_anonymous_name("匿名希望", IdentityRules(anonymous_patterns=("^匿名",)))


# ---------------------------------------------------------------- 官方出演者栏


def _fa(*names: str) -> list[FilmActor]:
    return [FilmActor(name=n, gender=ActorGender.FEMALE) for n in names]


def _same(a: str, b: str) -> bool:
    return a == b


def test_sdjs_286_official_cast_replaces_wrong_names_and_fills_missing() -> None:
    """FKM-286: 库里混进 5 个官方没有的名字、缺官方的 5 人 (报告第四节)."""
    official = ["官方一", "官方二", "官方三", "官方四", "官方五", "官方六", "官方七", "官方八"]
    wrong = ["错名一", "错名二", "错名三", "错名四", "错名五"]
    merged = _fa("官方四", "官方七", "官方八", *wrong)
    sources = [("dmm", _fa(*official)), ("javbus", _fa(*merged_names(merged))), ("local_nfo", _fa(*wrong))]
    out = reconcile_official_cast(merged, sources, same=_same, min_groups=3)
    assert out.applied
    assert sorted(a.name for a in out.actors) == sorted(official)
    assert set(out.removed) == set(wrong) and set(out.added) == set(official) - {"官方四", "官方七", "官方八"}


def merged_names(actors: list[FilmActor]) -> list[str]:
    return [a.name for a in actors]


def test_extra_name_kept_only_with_enough_independent_non_official_sources() -> None:
    merged = _fa("演员甲", "演员乙")
    official = _fa("演员甲", "演员丙")
    sources = [("dmm", official), ("javbus", _fa("演员甲", "演员乙")), ("avbase", _fa("演员甲", "演员乙"))]
    kept2 = reconcile_official_cast(merged, sources, same=_same, min_groups=2)
    assert "演员乙" in [a.name for a in kept2.actors]
    kept3 = reconcile_official_cast(merged, sources, same=_same, min_groups=3)
    assert "演员乙" not in [a.name for a in kept3.actors] and "演员丙" in [a.name for a in kept3.actors]


def test_user_approved_costar_is_never_removed_by_official_cast_reconcile() -> None:
    """用户采纳过的共演 (approved_costars) 不因官方名单没有、来源组不够而删掉."""
    merged = _fa("演员甲", "演员乙")
    sources = [("dmm", _fa("演员甲", "演员丙")), ("javbus", _fa("演员甲", "演员乙"))]
    dropped = reconcile_official_cast(merged, sources, same=_same, min_groups=3)
    assert "演员乙" in dropped.removed
    kept = reconcile_official_cast(merged, sources, same=_same, min_groups=3, keep=["演员乙"])
    assert "演员乙" in [a.name for a in kept.actors] and "演员乙" not in kept.removed
    assert "演员丙" in kept.added  # 官方有而名单漏的照常补


_SBNS = ("白坂ゆり", "白坂百合")


@pytest.mark.parametrize(
    ("merged", "official", "links", "keep", "expected", "renamed"),
    [
        # SBNS-012: 名单里的歧义名与官方写法连得上、各剩一人 -> 官方写法顶替这个位置
        (
            ["甲", "白坂ゆり", "乙"],
            ["甲", "乙", "白坂百合"],
            [_SBNS],
            [],
            ["甲", "白坂百合", "乙"],
            {"白坂ゆり": "白坂百合"},
        ),
        # 连不上: 照旧 (官方补入, 名单那位按来源组留着)
        (["甲", "白坂ゆり"], ["甲", "白坂百合"], [], [], ["甲", "白坂ゆり", "白坂百合"], {}),
        # 官方剩两人 / 名单剩两人: 位置对不上, 不猜
        (["甲", "白坂ゆり"], ["甲", "白坂百合", "丙"], [_SBNS], [], ["甲", "白坂ゆり", "白坂百合", "丙"], {}),
        (["甲", "白坂ゆり", "丁"], ["甲", "白坂百合"], [_SBNS], [], ["甲", "白坂ゆり", "丁", "白坂百合"], {}),
        # 用户采纳过的共演不被顶替
        (["甲", "白坂ゆり"], ["甲", "白坂百合"], [_SBNS], ["白坂ゆり"], ["甲", "白坂ゆり", "白坂百合"], {}),
    ],
)
def test_linked_leftover_takes_the_official_spelling(
    merged: list[str],
    official: list[str],
    links: list[tuple[str, str]],
    keep: list[str],
    expected: list[str],
    renamed: dict[str, str],
) -> None:
    """(fork) 官方与名单各剩恰好一人、经演员库连得上: 同一个位置上的同一人, 用官方写法, 不当成两个人."""
    pairs = {frozenset(p) for p in links}
    sources = [("dmm", _fa(*official)), ("javbus", _fa(*merged))]
    out = reconcile_official_cast(
        _fa(*merged),
        sources,
        same=_same,
        min_groups=1,
        keep=keep,
        linked=lambda a, b: frozenset((a, b)) in pairs,
    )
    assert [a.name for a in out.actors] == expected
    assert {old: new for old, (new, _) in out.renamed.items()} == renamed
    assert not set(renamed.values()) & set(out.added)
    plain = reconcile_official_cast(_fa(*merged), sources, same=_same, min_groups=1, keep=keep)
    assert not plain.renamed  # 不给 linked 就不顶替


def test_no_official_list_or_misaligned_one_leaves_cast_alone() -> None:
    merged = _fa("甲", "乙")
    assert not reconcile_official_cast(merged, [("javbus", _fa("甲", "乙"))], same=_same).applied
    assert not reconcile_official_cast(merged, [("dmm", _fa("丙", "丁"))], same=_same).applied  # 零交集 = 误配


# ---------------------------------------------------------------- 官方现名


def _view(
    number: str, official: list[tuple[str, str | None]], others: tuple[str, ...] = (), web: tuple[str, ...] = ()
) -> FilmOfficialView:
    return FilmOfficialView(number, tuple(official), frozenset(others), frozenset(web))


def test_official_name_from_position_with_corroboration_or_two_films() -> None:
    one = [_view("FKJ-126", [("演员长名", None)], web=("演员长名",))]
    got = decide_official_name("短名", [], one)
    assert got is not None and got.name == "演员长名" and got.basis == "official_cast_corroborated"
    lone = [_view("FKJ-126", [("演员长名", None)])]
    assert decide_official_name("短名", [], lone) is None  # 一部片、没有独立来源: 不改
    two = [_view("A-1", [("演员癸", "555")]), _view("A-2", [("演员癸", "555")])]
    assert decide_official_name("Alice", [], two) is not None
    assert decide_official_name("Alice", [], lone[:0] + two[:1], known_ids=("555",)) is not None  # 已知女优编号
    assert decide_official_name("Alice", [], two[:1]) is None


def test_official_name_ignores_when_already_official_or_ambiguous() -> None:
    assert decide_official_name("Tiny Lu", [], [_view("W-1", [("Tiny Lu", "7")])]) is None
    assert decide_official_name("Tiny", ["Tiny Lu"], [_view("W-1", [("Tiny Lu", "7")])]) is None  # 官方名已是别名
    many = [_view("X-1", [("甲", None), ("乙", None)])]
    assert decide_official_name("丙", [], many) is None  # 剩两个: 不知道是哪个
    other_actor = [_view("X-1", [("甲", None), ("乙", None)], others=("乙",), web=("甲",))]
    assert decide_official_name("丙", [], other_actor) is not None


_BRACKET_TWO = [_view("A-1", [("新名甲（别名乙）", None)]), _view("A-2", [("新名甲（别名乙）", None)])]


@pytest.mark.parametrize(
    ("current", "aliases", "views", "want"),
    [
        # 官方署名「名（别名）」的括号外就是她: 已经写着她, 不改名, 更不改成带括号的整串
        ("七海甲", [], [_view("M-1", [("七海甲（七瀬甲）", None)]), _view("M-2", [("七海甲（七瀬甲）", None)])], None),
        # 括号里是她的现名 (DMM 把别的写法放在括号外): 这部片也已经写着她
        ("モカ", [], [_view("S-353", [("ERIKA（モカ、MOKA）", None)], web=("ERIKA（モカ、MOKA）",))], None),
        (
            "大沢甲",
            [],
            [_view("J-1", [("晶甲（新井甲、大沢甲）", None)]), _view("J-2", [("晶甲（新井甲、大沢甲）", None)])],
            None,
        ),
        # 括号里是她的别名: 同上
        ("现名丁", ["别名乙"], _BRACKET_TWO, None),
        # 她不在括号里: 按括号外的名字投票, 改成的名字不带括号
        ("旧名丙", [], _BRACKET_TWO, ("新名甲", "official_cast_position")),
        # 网上来源写的也是带括号的整串: 按括号外的名字算作证
        (
            "旧名丙",
            [],
            [_view("A-1", [("新名甲（别名乙）", None)], web=("新名甲（别名乙）",))],
            ("新名甲", "official_cast_corroborated"),
        ),
        # 同片别的演员占了括号里的写法: 剩下的就不是她
        (
            "旧名丙",
            [],
            [_view("A-1", [("新名甲（别名乙）", None), ("戊", None)], others=("别名乙",), web=("戊",))],
            ("戊", "official_cast_corroborated"),
        ),
    ],
)
def test_official_name_splits_bracketed_credits(
    current: str, aliases: list[str], views: list[FilmOfficialView], want: tuple[str, str] | None
) -> None:
    got = decide_official_name(current, aliases, views)
    assert (None if got is None else (got.name, got.basis)) == want


def test_simplified_spelling_variant_is_fixed_with_one_film() -> None:
    """叶月甲 (JavLibrary 简体页转出来的) -> 葉月甲: 比对键相同的写法, 官方名单一部片即改."""
    got = decide_official_name("叶月甲", [], [_view("FKK-491", [("葉月甲", None)])])
    assert got is not None and got.name == "葉月甲" and got.basis == "spelling_variant"


# ---------------------------------------------------------------- 占位日期交叉检验


def _entry(site: str, value: str, kind: str = KIND_MONTH_DAY) -> PlaceholderEntry:
    return PlaceholderEntry(site, kind, value, 30, 500, 20.0)


def test_cross_check_drops_genuine_dates_and_keeps_placeholders() -> None:
    entries = [_entry("minnano", "07-07"), _entry("minnano", "11-30")]
    per: dict[int, dict[str, str]] = {}
    for i in range(6):  # 07-07: 别的独立来源给同一天 -> 真生日
        per[i] = {"minnano": f"199{i}-07-07", "javdb": f"199{i}-07-07"}
    for i in range(6, 12):  # 11-30: 别的来源同年份、月日不同 -> 占位
        per[i] = {"minnano": f"199{i - 6}-11-30", "javdb": f"199{i - 6}-04-02"}
    kept, stats = cross_check_placeholders(entries, per)
    assert [(e.site, e.value) for e in kept] == [("minnano", "11-30")]
    assert {s.label: s.verdict for s in stats} == {"minnano:07-07": "genuine", "minnano:11-30": "placeholder"}


def test_cross_check_parameters_and_unverified_are_kept() -> None:
    entries = [_entry("minnano", "11-30")]
    per = {i: {"minnano": f"199{i}-11-30", "javdb": f"199{i}-04-02" if i < 3 else f"199{i}-11-30"} for i in range(6)}
    # 3 冲突 / 3 一致: 比例 0.5
    assert cross_check_placeholders(entries, per, CrossCheckConfig(min_conflict_ratio=0.6))[0] == []
    assert cross_check_placeholders(entries, per, CrossCheckConfig(min_conflict_ratio=0.4))[0] == entries
    # 可比的演员不足 min_pairs: 没法核对, 保留
    assert cross_check_placeholders(entries, per, CrossCheckConfig(min_pairs=10))[1][0].verdict == "unverified"
    assert cross_check_placeholders(entries, per, CrossCheckConfig(min_pairs=10))[0] == entries


def test_cross_check_ignores_copying_group_and_other_years() -> None:
    entries = [_entry("minnano", "11-30")]
    per = {
        i: {"minnano": f"199{i}-11-30", "avwiki_perfect": f"199{i}-04-02", "javdb": f"198{i}-04-02"} for i in range(6)
    }
    group = {"avwiki_perfect": "minnano"}.get
    kept, stats = cross_check_placeholders(entries, per, group_of=lambda s: group(s, s))
    assert stats[0].pairs == 0 and kept == entries  # 抄录组不算独立来源, 年份不同不可比


def test_cross_check_day_kind_compares_year_month() -> None:
    entries = [_entry("minnano", "30", KIND_DAY)]
    per = {i: {"minnano": f"199{i}-06-30", "javdb": f"199{i}-06-12"} for i in range(5)}
    assert cross_check_placeholders(entries, per)[0] == entries
