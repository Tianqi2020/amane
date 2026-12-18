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
    results = {"minnano": _m("1990-01-01"), "av_league": _m("1990-01-02"), "javdb": _m("1990-01-02")}
    vote = _vote(results)
    assert vote.winner == "1990-01-02"
    custom = {**DEFAULT_BIRTHDAY_TIERS, "minnano": "official"}
    vote = _vote(results, tiers=custom)
    assert vote.winner == "1990-01-01"
    assert tier_rank(custom, "minnano") == 0 and tier_rank(custom, "unknown_site") == 1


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
