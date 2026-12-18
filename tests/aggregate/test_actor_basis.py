"""库内已有的演员标量值要经过核对才算一票 (台账 Q207, 用户 12-18 定): 依据记录与「库内一票」的资格; 全部用合成数据."""

from __future__ import annotations

import pytest

from amane.aggregate.actor_basis import (
    KIND_MANUAL,
    KIND_MULTI,
    basis_key,
    encode_basis,
    is_verified,
    parse_basis,
)
from amane.aggregate.actor_identity import (
    FilmRefs,
    LibraryValue,
    library_values,
    merge_actor_checked,
    resolve_site_results,
    stored_values,
    vote_fields,
)
from amane.crawlers.actor import ActorMetadata

ORDER = ["minnano", "avbase", "wikipedia", "javdatabase", "javdb"]


def _meta(**kw: object) -> ActorMetadata:
    return ActorMetadata.model_validate({"name": "X", **kw})


def test_basis_roundtrip_and_garbage() -> None:
    assert parse_basis(encode_basis(KIND_MULTI, "minnano", "1990-01-01", 3)) == (KIND_MULTI, "minnano", "1990-01-01")
    assert parse_basis(encode_basis(KIND_MANUAL, "", 88)) == (KIND_MANUAL, "", "88")
    assert parse_basis("garbage") is None and parse_basis(None) is None and parse_basis("") is None


@pytest.mark.parametrize(
    ("sources", "expected"),
    [
        ({}, False),  # 没有任何记录 (存量)
        ({"birthday": "minnano"}, False),  # 单一来源
        ({"birthday": "local_nfo"}, False),  # 旧 NFO
        ({"birthday": "local_nfo:legacy"}, False),
        ({"birthday": "minnano", "birthday#basis": encode_basis(KIND_MULTI, "minnano", "1990-01-01", 2)}, True),
        # 值被别的途径改过: 记录里的取值对不上, 不当核对过
        ({"birthday": "minnano", "birthday#basis": encode_basis(KIND_MULTI, "minnano", "1991-01-01", 2)}, False),
        # 来源被改过: 不再是当时核对的那一版
        ({"birthday": "avbase", "birthday#basis": encode_basis(KIND_MULTI, "minnano", "1990-01-01", 2)}, False),
        # 多源依据的来源是旧 NFO: 不算
        ({"birthday": "local_nfo", "birthday#basis": encode_basis(KIND_MULTI, "local_nfo", "1990-01-01", 2)}, False),
        # 人工审定: 来源是什么都算 (含旧 NFO), 但取值要对得上
        ({"birthday": "local_nfo", "birthday#basis": encode_basis(KIND_MANUAL, "local_nfo", "1990-01-01")}, True),
        ({"birthday": "minnano", "birthday#basis": encode_basis(KIND_MANUAL, "minnano", "1999-01-01")}, False),
        ({"birthday": "manual"}, True),  # 人工写入
    ],
)
def test_is_verified(sources: dict[str, str], expected: bool) -> None:
    assert is_verified("birthday", "1990-01-01", sources) is expected


def test_library_values_only_counts_verified_unlocked_values() -> None:
    cur = {"birthday": "1990-01-01", "height": 160, "hip": 88, "bust": None}
    sources = {
        "birthday": "minnano",
        "birthday#basis": encode_basis(KIND_MULTI, "minnano", "1990-01-01", 2),
        "height": "javdb",  # 单一来源
        "hip": "local_nfo",
    }
    assert library_values(cur, sources) == {"birthday": LibraryValue("1990-01-01", "minnano")}
    assert library_values(cur, sources, locked=["birthday"]) == {}


def test_stored_values_skip_nfo_unknown_locked_and_empty() -> None:
    cur = {"birthday": "1990-01-01"}
    assert stored_values(cur, {"birthday": "javdb"}) == {"birthday": LibraryValue("1990-01-01", "javdb")}
    assert stored_values(cur, {"birthday": "local_nfo"}) == {}
    assert stored_values(cur, {}) == {}
    assert stored_values(cur, {"birthday": "javdb"}, locked=["birthday"]) == {}
    assert stored_values({"birthday": None}, {"birthday": "javdb"}) == {}


# --- 规则 3: 新值只有一个来源、又和库里值差一年以上 -> 转人工审 ---


def _vote(results: dict[str, ActorMetadata], stored: str | None, origin: str = "javdb", **kw: object):
    return vote_fields(
        results,
        {},
        order=ORDER,
        fields=["birthday"],
        tiebreak_fields=["birthday"],
        stored={"birthday": LibraryValue(stored, origin)} if stored else None,
        **kw,  # type: ignore[arg-type]
    )["birthday"]


def test_single_new_source_far_from_unverified_stored_value_goes_to_review() -> None:
    vote = _vote({"minnano": _meta(birthday="1993-11-11")}, "1990-02-02")
    assert vote.conflict and vote.winner is None and vote.single_source
    assert dict(vote.candidates) == {"1993-11-11": ("minnano",), "1990-02-02": ("库内",)}


@pytest.mark.parametrize("new", ["1990-12-31", "1990-02-03", "1989-06-01"])  # 差不到一年: 小修正, 照常采用
def test_single_new_source_within_a_year_is_adopted(new: str) -> None:
    vote = _vote({"minnano": _meta(birthday=new)}, "1990-02-02")
    assert not vote.conflict and vote.winner == new and vote.winner_site == "minnano" and vote.groups == 1


def test_two_independent_sources_agreeing_beat_the_stored_value() -> None:
    vote = _vote({"minnano": _meta(birthday="1993-11-11"), "javdb": _meta(birthday="1993-11-11")}, "1990-02-02")
    assert not vote.conflict and vote.winner == "1993-11-11" and vote.groups == 2


def test_copying_site_agreeing_with_minnano_is_not_a_second_source() -> None:
    """minnano 与抄它的 javdatabase 一致只算一票: 不记多源核对, 与库里没核对过的旧值差一年以上仍转审."""
    vote = _vote({"minnano": _meta(birthday="1993-11-11"), "javdatabase": _meta(birthday="1993-11-11")}, "1990-02-02")
    assert vote.conflict and vote.single_source


def test_copying_sites_count_as_one_source_so_still_go_to_review() -> None:
    vote = _vote({"avbase": _meta(birthday="1993-11-11"), "wikipedia": _meta(birthday="1993-11-11")}, "1990-02-02")
    assert vote.conflict and vote.single_source  # avbase 抄 wikipedia: 同组, 只算一个来源


def test_same_value_or_no_stored_value_is_untouched() -> None:
    assert _vote({"minnano": _meta(birthday="1990-02-02")}, "1990-02-02").winner == "1990-02-02"
    assert _vote({"minnano": _meta(birthday="1993-11-11")}, None).winner == "1993-11-11"


def test_year_only_stored_value_uses_whole_years() -> None:
    assert _vote({"minnano": _meta(birthday="1995-03-03")}, "1990").conflict
    assert not _vote({"minnano": _meta(birthday="1990-03-03")}, "1990").conflict


def test_verified_library_value_is_handled_by_the_vote_not_the_single_source_rule() -> None:
    """库内值核对过 (算一票): 与单一新来源 1 : 1 平票, 生日差得多就算冲突, 原有规则; 不会被当成 single_source."""
    lib = {"birthday": LibraryValue("1990-02-02", "minnano")}
    vote = vote_fields(
        {"javdatabase": _meta(birthday="1993-11-11")},
        {},
        order=ORDER,
        fields=["birthday"],
        tiebreak_fields=["birthday"],
        library={"birthday": LibraryValue("1990-02-02", "avbase")},
        stored=lib,
    )["birthday"]
    assert vote.conflict and not vote.single_source


# --- 依据记录: 多源核对采用时记, 单一来源 / 平票不记 ---


def _merged(results: dict[str, ActorMetadata | None]):
    res = resolve_site_results(results, FilmRefs(), display_name="X", order=ORDER)
    return merge_actor_checked(results, res, profile_sites=ORDER, image_sites=[])


def test_two_independent_sources_agreeing_records_multi_basis() -> None:
    out = _merged({"minnano": _meta(birthday="1990-01-01"), "javdb": _meta(birthday="1990-01-01")})
    assert out.birthday == "1990-01-01" and out.field_sources["birthday"] == "minnano"
    assert parse_basis(out.field_sources[basis_key("birthday")]) == (KIND_MULTI, "minnano", "1990-01-01")
    assert is_verified("birthday", out.birthday, out.field_sources)


def test_single_source_or_copying_sites_record_no_basis() -> None:
    single = _merged({"minnano": _meta(birthday="1990-01-01")})
    assert single.birthday == "1990-01-01" and basis_key("birthday") not in single.field_sources
    copying = _merged({"avbase": _meta(birthday="1990-01-01"), "wikipedia": _meta(birthday="1990-01-01")})
    assert copying.birthday == "1990-01-01" and basis_key("birthday") not in copying.field_sources


def test_tie_broken_by_source_order_records_no_basis() -> None:
    out = _merged({"minnano": _meta(birthday="1990-01-01"), "javdb": _meta(birthday="1993-03-03")})
    assert out.birthday == "1990-01-01" and basis_key("birthday") not in out.field_sources


def test_multi_basis_not_recorded_when_minnano_and_javdatabase_agree() -> None:
    out = _merged({"minnano": _meta(birthday="1990-01-01"), "javdatabase": _meta(birthday="1990-01-01")})
    assert out.birthday == "1990-01-01" and basis_key("birthday") not in out.field_sources
