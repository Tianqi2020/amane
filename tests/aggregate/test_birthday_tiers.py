"""生日表决分档、抄录站同票、只差年份规则 (用户 12-18)."""

from typing import Any

from amane.aggregate.actor_identity import (
    DEFAULT_BIRTHDAY_TIERS,
    Evidence,
    FieldVote,
    apply_year_only_rule,
    source_group,
    tier_rank,
    vote_fields,
)
from amane.crawlers.actor.models import ActorMetadata


def _m(birthday: str) -> ActorMetadata:
    return ActorMetadata(name="某人", birthday=birthday)


def _vote(results: dict[str, ActorMetadata], **kw: Any) -> FieldVote:
    kw.setdefault("tiers", DEFAULT_BIRTHDAY_TIERS)
    ev = dict.fromkeys(results, Evidence.NONE)
    return vote_fields(results, ev, order=list(results), fields=["birthday"], **kw)["birthday"]


def test_copy_sites_share_one_vote_with_minnano() -> None:
    assert {source_group(s) for s in ("minnano", "avwiki_perfect", "sougouwiki", "javdatabase")} == {"minnano"}


def test_higher_tier_beats_low_tier_majority() -> None:
    results = {
        "minnano": _m("1990-08-14"),
        "avbase": _m("1991-08-14"),
        "wikidata": _m("1991-08-14"),
        "av_league": _m("1990-08-14"),
    }
    # 低档两个独立组 (avbase 与 wikipedia 同组算一票) 也压不过高档
    vote = _vote(results)
    assert vote.winner == "1990-08-14" and not vote.conflict
    assert "1991-08-14" in vote.candidates  # 低档取值仍留在候选里


def test_same_tier_uses_majority_and_tiers_are_configurable() -> None:
    results = {"minnano": _m("1990-01-01"), "av_league": _m("1990-01-02"), "javstash": _m("1990-01-02")}
    vote = _vote(results)
    assert vote.winner == "1990-01-02"
    custom = {**DEFAULT_BIRTHDAY_TIERS, "minnano": "official"}
    vote = _vote(results, tiers=custom)
    assert vote.winner == "1990-01-01"
    assert tier_rank(custom, "minnano") == 0 and tier_rank(custom, "unknown_site") == tier_rank(
        DEFAULT_BIRTHDAY_TIERS, "javdb"
    )  # 表里没有的站按低可信


def test_year_only_difference_keeps_default_year_and_records_the_other() -> None:
    vote = _vote({"minnano": _m("1990-08-14"), "avbase": _m("1992-08-14")})
    votes = {"birthday": vote}
    apply_year_only_rule(votes, earliest_release="2010-01-01", order=["minnano", "avbase"])
    assert votes["birthday"].winner == "1990-08-14" and votes["birthday"].alt_years == (("1992-08-14", ("avbase",)),)
    assert votes["birthday"].year_rule == ""


def test_age_contradiction_switches_to_other_year() -> None:
    vote = _vote({"minnano": _m("1995-08-14"), "avbase": _m("1990-08-14")})
    votes = {"birthday": vote}
    # 按 1995 算, 2010 年首作时才 14 岁: 硬矛盾, 改用 avbase 的年份
    apply_year_only_rule(votes, earliest_release="2010-01-01", order=["minnano", "avbase"])
    got = votes["birthday"]
    assert got.winner == "1990-08-14" and got.year_rule == "age18" and got.alt_years == (("1995-08-14", ("minnano",)),)
    # 另一个年份同样矛盾时不改
    votes = {"birthday": _vote({"minnano": _m("1995-08-14"), "avbase": _m("1996-08-14")})}
    apply_year_only_rule(votes, earliest_release="2010-01-01", order=["minnano", "avbase"])
    assert votes["birthday"].winner == "1995-08-14" and votes["birthday"].year_rule == ""


# --- 审核修补 (PR 308) ---

from amane.aggregate.actor_identity import LibraryValue, resolve_site_results  # noqa: E402
from amane.aggregate.actor_vote import minority_conflicts  # noqa: E402

_ORDER = ["minnano", "av_league", "javdb", "javdatabase", "sougouwiki", "avbase", "wikipedia"]


def _lib(value: str, origin: str) -> dict[str, LibraryValue]:
    return {"birthday": LibraryValue(value, origin)}


def _v(
    results: dict[str, ActorMetadata], library: dict[str, LibraryValue] | None = None, stored: bool = True
) -> FieldVote:
    return vote_fields(
        results,
        dict.fromkeys(results, Evidence.NONE),
        order=_ORDER,
        fields=["birthday"],
        tiebreak_fields=["birthday"],
        library=library,
        stored=library if stored else None,
        tiers=DEFAULT_BIRTHDAY_TIERS,
    )["birthday"]


def test_library_value_dropped_by_copy_group_still_goes_through_single_source_check() -> None:
    """库内 1990-02-02 (minnano), 本次只有抄 minnano 的 javdatabase 给 1993-11-11: 库内值作废但不能被单一来源悄悄改掉."""
    vote = _v({"javdatabase": _m("1993-11-11")}, _lib("1990-02-02", "minnano"))
    assert vote.conflict and vote.single_source


def test_library_value_from_copy_site_does_not_let_minnano_win_silently() -> None:
    results = {"minnano": _m("1990-05-05"), "javdb": _m("1980-01-01")}
    vote = _v(results, _lib("1980-01-01", "sougouwiki"))
    assert vote.conflict and vote.single_source


def test_verified_library_value_is_not_tiered_by_its_single_origin() -> None:
    """核对过的库内值 (记录的来源是低档 avbase) 参与计票, 本次只有 minnano 给远处的值: 平票转冲突, 不被取代."""
    vote = _v({"minnano": _m("1993-11-11")}, _lib("1990-02-02", "avbase"), stored=False)
    assert vote.conflict and vote.winner is None


def test_low_tier_copy_site_does_not_leak_into_the_high_tier_count() -> None:
    """minnano 1990 / javdatabase 1992 / av_league 1992: javdatabase 是低档, 先剔除再分票, 平票按来源顺序取 minnano, 不记多源核对."""
    vote = _v({"minnano": _m("1990-05-05"), "javdatabase": _m("1992-01-01"), "av_league": _m("1992-01-01")}, None)
    assert vote.winner == "1990-05-05" and vote.tiebreak == "priority" and vote.groups == 1


def test_age18_switch_recounts_groups_and_records_another_basis() -> None:
    from amane.aggregate.actor_basis import KIND_AGE18, basis_key, parse_basis
    from amane.aggregate.actor_identity import FilmRefs, merge_actor_checked

    results: dict[str, ActorMetadata | None] = {
        "minnano": _m("2001-05-05"),
        "av_league": _m("2001-05-05"),
        "wikipedia": _m("1998-05-05"),
    }
    res = resolve_site_results(
        results,
        FilmRefs(dates=("2018-06-01",)),
        display_name="某人",
        order=_ORDER,
        tiers=DEFAULT_BIRTHDAY_TIERS,
    )
    vote = res.votes["birthday"]
    assert vote.winner == "1998-05-05" and vote.year_rule == "age18" and vote.groups == 1
    merged = merge_actor_checked(results, res, profile_sites=_ORDER, image_sites=[])
    basis = parse_basis(merged.field_sources[basis_key("birthday")])
    assert basis is not None and basis[0] == KIND_AGE18


def test_eighteenth_birthday_is_compared_by_date() -> None:
    votes = {"birthday": _v({"minnano": _m("2000-03-01"), "avbase": _m("1990-03-01")})}
    apply_year_only_rule(votes, earliest_release="2018-03-01", order=_ORDER, tiers=DEFAULT_BIRTHDAY_TIERS)
    assert votes["birthday"].winner == "2000-03-01" and votes["birthday"].year_rule == ""  # 当天恰满 18 岁
    votes = {"birthday": _v({"minnano": _m("2000-03-02"), "avbase": _m("1990-03-02")})}
    apply_year_only_rule(votes, earliest_release="2018-03-01", order=_ORDER, tiers=DEFAULT_BIRTHDAY_TIERS)
    assert votes["birthday"].year_rule == "age18"
    votes = {"birthday": _v({"minnano": _m("2000-02-29"), "avbase": _m("1992-02-29")})}
    apply_year_only_rule(votes, earliest_release="2018-02-28", order=_ORDER, tiers=DEFAULT_BIRTHDAY_TIERS)
    assert votes["birthday"].year_rule == "age18"  # 2 月 29 日出生的 3 月 1 日满岁, 2 月 28 日还不满


def test_year_only_exemption_needs_an_official_tier_source() -> None:
    """只差年份的免审只在有官方档来源参与时生效; 没有官方档来源时少数来源差一年以上照常转审."""
    results = {"minnano": _m("1990-05-05"), "av_league": _m("1990-05-05"), "avbase": _m("1992-05-05")}
    res = resolve_site_results(results, {}, display_name="某人", order=_ORDER, tiers=DEFAULT_BIRTHDAY_TIERS)  # type: ignore[arg-type]
    assert [v.field for v in minority_conflicts(res, DEFAULT_BIRTHDAY_TIERS)] == ["birthday"]
    official = {**DEFAULT_BIRTHDAY_TIERS, "av_league": "official"}
    res2 = resolve_site_results(results, {}, display_name="某人", order=_ORDER, tiers=official)  # type: ignore[arg-type]
    assert minority_conflicts(res2, official) == []


def test_user_tier_table_official_high_low_and_default_low() -> None:
    """用户 12-20 定的分档 (取代 12-19 的三档): 片商官方 > 本人 > 事务所 > DMM 档案; 聚合站 AV-LEAGUE、minnano、javstash 高可信, 其余低可信; Wikipedia / Wikidata 最低."""
    for site in ("official", "prestige", "mgstage"):
        assert tier_rank(DEFAULT_BIRTHDAY_TIERS, site) == 0, site
    for site in ("dmm", "wayback_dmm", "r18dev"):
        assert tier_rank(DEFAULT_BIRTHDAY_TIERS, site) == 3, site
    for site in ("av_league", "minnano", "javstash"):
        assert tier_rank(DEFAULT_BIRTHDAY_TIERS, site) == 4, site
    for site in ("javdb", "sougouwiki", "avbase", "stashdb", "some_new_aggregator"):
        assert tier_rank(DEFAULT_BIRTHDAY_TIERS, site) == 5, site
    for site in ("wikipedia", "wikidata"):
        assert tier_rank(DEFAULT_BIRTHDAY_TIERS, site) == 6, site


def test_official_source_wins_year_only_difference_over_high_tier() -> None:
    """只差年份以官方为准: 官方档来源参与时取它的年份 (官方档此前一个站都没有, 这条永远用不上)."""
    vote = _vote({"dmm": _m("1992-08-14"), "minnano": _m("1990-08-14"), "av_league": _m("1990-08-14")})
    votes = {"birthday": vote}
    apply_year_only_rule(votes, earliest_release="2015-01-01", order=["minnano", "av_league", "dmm"])
    assert votes["birthday"].winner == "1992-08-14"
    assert votes["birthday"].alt_years == (("1990-08-14", ("minnano", "av_league")),)


# --- 12-20 五档: 片商官方 > 本人 > 事务所 > DMM 档案 > (聚合站) > Wikipedia / Wikidata ---


def test_default_ladder_follows_the_user_defined_priority() -> None:
    from amane.aggregate.actor_identity import BIRTHDAY_TIER_NAMES

    # 本人 / 事务所两档还没有来源爬虫, 只在档次名里留位置 (排在官方与 DMM 档案之间)
    assert BIRTHDAY_TIER_NAMES[:4] == ("official", "personal", "agency", "dmm_profile")
    ranks = [tier_rank(DEFAULT_BIRTHDAY_TIERS, site) for site in ("prestige", "dmm", "minnano", "javdb", "wikipedia")]
    assert ranks == sorted(ranks) and len(set(ranks)) == len(ranks)
    # r18dev 的女优资料取自 DMM, 与 DMM 女优档案同档; Wikidata 与 Wikipedia 同档且最低
    assert tier_rank(DEFAULT_BIRTHDAY_TIERS, "r18dev") == tier_rank(DEFAULT_BIRTHDAY_TIERS, "dmm")
    assert tier_rank(DEFAULT_BIRTHDAY_TIERS, "wikidata") == tier_rank(DEFAULT_BIRTHDAY_TIERS, "wikipedia")
    assert tier_rank(DEFAULT_BIRTHDAY_TIERS, "wikipedia") > tier_rank(DEFAULT_BIRTHDAY_TIERS, "javdb")


def test_dmm_profile_beats_aggregators_and_wikipedia_is_last() -> None:
    results = {
        "minnano": _m("1990-08-14"),
        "dmm": _m("1991-08-14"),
        "wikipedia": _m("1992-08-14"),
    }
    vote = _vote(results)
    assert vote.winner == "1991-08-14" and not vote.conflict  # DMM 档案档压过 minnano
    vote = _vote({"minnano": _m("1990-08-14"), "wikipedia": _m("1990-01-01"), "wikidata": _m("1990-01-01")})
    assert vote.winner == "1990-08-14"  # 维基两站 (同组一票) 压不过更高档的 minnano


def test_maker_official_beats_dmm_profile_and_year_only_exemption_covers_all_official_ranks() -> None:
    from amane.aggregate.actor_vote import minority_conflicts

    vote = _vote({"prestige": _m("1990-08-14"), "dmm": _m("1991-08-14")})
    assert vote.winner == "1990-08-14"
    # 官方档里 DMM 档案也算: 它参与表决时, 只差年份不转待审
    only_dmm = _vote({"dmm": _m("1990-08-14"), "minnano": _m("1993-08-14")})
    res = type("R", (), {"votes": {"birthday": only_dmm}})()
    assert minority_conflicts(res, DEFAULT_BIRTHDAY_TIERS) == []  # type: ignore[arg-type]


def test_previous_default_table_saved_in_settings_is_replaced_by_the_new_default() -> None:
    from amane.config.manager import PREV_BIRTHDAY_TIERS, ActorScrapingConfig

    cfg = ActorScrapingConfig.model_validate({"birthday_source_tiers": dict(PREV_BIRTHDAY_TIERS)})
    assert cfg.birthday_source_tiers == DEFAULT_BIRTHDAY_TIERS
    assert cfg.birthday_source_tiers["wikidata"] == "wiki"


# --- 官方档按站类别匹配 (不写死片商站名) ---

import pytest  # noqa: E402

from amane.crawlers import site_roles  # noqa: E402
from amane.crawlers.registry import registry  # noqa: E402


def test_studio_official_sites_and_their_archives_rank_as_official_without_being_named() -> None:
    studio = {s for s in registry.sites() if (cls := registry.get(s)) is not None and cls.profile().studio_official}
    assert {"official", "mgstage", "prestige", "sod_select"} <= studio
    assert not studio & {"dmm", "javdb", "javbus", "wayback_dmm"}  # 发行方 / 聚合站不是片商官网
    for site in studio:
        assert site not in DEFAULT_BIRTHDAY_TIERS or site == "official"  # 默认表不再逐站点名
        assert tier_rank(DEFAULT_BIRTHDAY_TIERS, site) == 0, site
    for archive in ("wayback_official", "wayback_mgstage"):
        assert tier_rank(DEFAULT_BIRTHDAY_TIERS, archive) == 0, archive
    assert tier_rank(DEFAULT_BIRTHDAY_TIERS, "javdb") > tier_rank(DEFAULT_BIRTHDAY_TIERS, "wayback_dmm")


def test_category_tiers_are_adjustable_and_explicit_site_entry_wins() -> None:
    assert tier_rank({**DEFAULT_BIRTHDAY_TIERS, "official": "wiki"}, "mgstage") == tier_rank(
        DEFAULT_BIRTHDAY_TIERS, "wikipedia"
    )
    assert tier_rank({**DEFAULT_BIRTHDAY_TIERS, "wayback_official": "low"}, "wayback_mgstage") == tier_rank(
        DEFAULT_BIRTHDAY_TIERS, "javdb"
    )
    assert tier_rank({**DEFAULT_BIRTHDAY_TIERS, "mgstage": "low"}, "mgstage") == tier_rank(
        DEFAULT_BIRTHDAY_TIERS, "javdb"
    )


def test_new_studio_site_is_filed_under_official_automatically(monkeypatch: pytest.MonkeyPatch) -> None:
    assert tier_rank(DEFAULT_BIRTHDAY_TIERS, "newstudio") == tier_rank(DEFAULT_BIRTHDAY_TIERS, "javdb")
    monkeypatch.setattr(site_roles, "STUDIO_OFFICIAL_SITES", site_roles.STUDIO_OFFICIAL_SITES | {"newstudio"})
    assert tier_rank(DEFAULT_BIRTHDAY_TIERS, "newstudio") == 0


def test_official_studio_birthday_outvotes_aggregators() -> None:
    results = {"mgstage": _m("1990-08-14"), "minnano": _m("1991-08-14"), "av_league": _m("1991-08-14")}
    assert _vote(results).winner == "1990-08-14"
