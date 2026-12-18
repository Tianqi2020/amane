"""库里已核实的 content_id (``handlers/preferred_content_id``): 对得上番号 / 版次、有核实依据、没被否定才给偏好."""

from collections.abc import Mapping
from typing import Any

import pytest

from amane.crawlers.models import SearchHint
from amane.db.models import IdentityResolution, IdentityReview, IdentityReviewKind, IdentityReviewStatus
from amane.db.raw_archive import payload_sha256
from amane.handlers.preferred_content_id import (
    BASIS_IDENTITY,
    BASIS_MULTI_SOURCE,
    VerifiedId,
    _doubted,
    verified_content_ids,
)

DMM_URL = "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=ssis00497/"


def _snap(external_id: str, **extra: Any) -> dict[str, Any]:
    return {"number": "SSIS-497", "external_id": external_id, "release": "2021-05-01", **extra}


def _raw(**snapshots: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {key.replace("__", ":"): snap for key, snap in snapshots.items()}


def _call(raw: Mapping[str, Any], **kw: Any) -> dict[str, VerifiedId]:
    args: dict[str, Any] = {
        "number": "SSIS-497",
        "variant": "",
        "raw": raw,
        "external_ids": {},
        "locked_fields": [],
        "verdicts": [],
        "manual_external_ids": False,
        "identity_doubted": False,
    }
    return verified_content_ids(**{**args, **kw})


def _verdict(
    site_key: str, snap: Mapping[str, Any], verdict: str = "accepted", relation: str = "match", runtime: int = 120
) -> dict[str, Any]:
    return {
        "site_key": site_key,
        "verdict": verdict,
        "duration_relation": relation,
        "site_runtime": runtime,
        "payload_sha256": payload_sha256(snap),
    }


def _judgment(file_minutes: float = 120, **kw: Any) -> dict[str, Any]:
    """第二层当前判定: 文件时长与用户设的容差 (10% 与 5 分取大)."""
    return {"file_duration_s": file_minutes * 60, "tol_percent": 10.0, "tol_minutes": 5.0, **kw}


_BOTH = _raw(r18dev__jp=_snap("ssis00497"), dmm=_snap(DMM_URL))


def test_two_sources_pointing_at_the_same_cid_verify_both_sites() -> None:
    found = _call(_BOTH)
    assert found == {
        "dmm": VerifiedId(DMM_URL, BASIS_MULTI_SOURCE),  # DMM 给详情页地址 (配信 / 通販要分开)
        "r18dev": VerifiedId("ssis00497", BASIS_MULTI_SOURCE),
    }


def test_one_source_alone_has_no_evidence_but_an_identity_match_is() -> None:
    raw = _raw(r18dev__jp=_snap("ssis00497"))
    assert _call(raw) == {}
    snap = raw["r18dev:jp"]
    verdict = _verdict("r18dev:jp", snap)
    assert _call(raw, verdicts=[verdict], judgment=_judgment()) == {"r18dev": VerifiedId("ssis00497", BASIS_IDENTITY)}
    assert _call(raw, verdicts=[_verdict("r18dev:jp", snap, "released")], judgment=_judgment()) == {
        "r18dev": VerifiedId("ssis00497", BASIS_IDENTITY)
    }
    assert _call(raw, verdicts=[verdict]) == {}  # 没有第二层判定记录 (不知道文件时长): 不算核对


@pytest.mark.parametrize(
    "verdict",
    [
        {"duration_relation": "near"},  # 只是片长接近, 不算判过同一部
        {"duration_relation": "none", "site_runtime": None},
        {"payload_sha256": "someone-else"},  # 结论针对的是别的内容
        {
            "site_runtime": 130
        },  # 用户容差 (10%) 内的 match, 但不在 3 分钟 / 3% 的紧窗口里 (BUG-004: 奉行 2008 年那部 120 分, 文件 130 分)
    ],
)
def test_weak_or_stale_identity_verdicts_are_not_evidence(verdict: dict[str, Any]) -> None:
    raw = _raw(r18dev__jp=_snap("ssis00497"))
    assert _call(raw, verdicts=[{**_verdict("r18dev:jp", raw["r18dev:jp"]), **verdict}], judgment=_judgment()) == {}


def test_a_wide_tolerance_match_is_not_an_identity_check() -> None:
    """BUG-004 / BUG-023 的形状: 奉行 2008 年那部 120 分钟, 文件 130 分钟: 在用户容差 (10%) 内是 match, 但不在 3 分钟 / 3% 的紧窗口里, 单一来源不给偏好."""
    raw = _raw(r18dev__jp=_snap("ssis00497"))
    verdict = _verdict("r18dev:jp", raw["r18dev:jp"], runtime=120)
    assert _call(raw, verdicts=[verdict], judgment=_judgment(130)) == {}
    assert _call(raw, verdicts=[verdict], judgment=_judgment(121))  # 对照: 文件 121 分在紧窗口里就算核对


def test_the_tight_window_is_three_minutes_or_three_percent() -> None:
    raw = _raw(r18dev__jp=_snap("ssis00497"))
    snap = raw["r18dev:jp"]
    assert _call(raw, verdicts=[_verdict("r18dev:jp", snap, runtime=120)], judgment=_judgment(122.5))  # 差 2.5 分
    assert not _call(
        raw, verdicts=[_verdict("r18dev:jp", snap, runtime=120)], judgment=_judgment(124)
    )  # 差 4 分 > max(3, 3.6)


def test_the_two_languages_of_one_site_are_one_source() -> None:
    raw = _raw(r18dev__jp=_snap("ssis00497"), r18dev__zh_cn=_snap("ssis00497"))
    assert _call(raw) == {}
    assert _call(_raw(r18dev__jp=_snap("ssis00497"), r18dev__zh_cn=_snap("ssis00498"))) == {}  # 自己都不一致


@pytest.mark.parametrize("doubt", ["excluded", "held", "disputed", "demoted"])
def test_a_site_doubted_by_the_identity_check_is_not_preferred(doubt: str) -> None:
    found = _call(_BOTH, verdicts=[{"site_key": "r18dev:jp", "verdict": doubt}])
    assert "r18dev" not in found
    assert "dmm" not in found  # 被质疑的站不能再给另一个站作证 (多源一致要两个可用来源)


@pytest.mark.parametrize("relation", ["near", "far"])
def test_a_source_off_the_file_duration_neither_gets_nor_gives_support(relation: str) -> None:
    found = _call(_BOTH, verdicts=[{"site_key": "r18dev:jp", "verdict": "accepted", "duration_relation": relation}])
    assert found == {}


def test_a_demoted_or_disputed_mark_on_the_snapshot_itself_is_not_support() -> None:
    marked = _raw(r18dev__jp=_snap("ssis00497", _identity={"state": "demoted"}), dmm=_snap(DMM_URL))
    assert _call(marked) == {}  # 数据照常当证据, 但缓存模式不复用的快照不给另一个站作证


def test_a_fresh_site_does_not_vouch_for_the_other_one() -> None:
    """dmm 被点名重刮: 它不能再给 r18dev 作证 (多源一致只剩 r18dev 一个来源)."""
    assert _call(_BOTH, fresh_sites=["dmm"]) == {}


@pytest.mark.parametrize("decision", ["held", "discredited", "vote"])
def test_a_doubted_witness_decision_gives_no_preference(decision: str) -> None:
    """SKSK-001 / SKSK-003 / TEN-019 一类: 文件证据被质疑、扣着或来源在投票, 选中的商品本身还没定."""
    assert _call(_BOTH, judgment=_judgment(witness_decision=decision)) == {}
    assert _call(_BOTH, judgment=_judgment(witness_decision="file", witness_strength="strong"))  # 其他结论不影响


def test_ten_019_near_and_discredited_with_both_sources_on_one_cid() -> None:
    """TEN-019: r18dev 与 DMM 指向同一个 cid, 但片长 near 且文件证据被质疑: 不给偏好 (多源一致不能当依据)."""
    verdicts = [
        {"site_key": "r18dev:jp", "verdict": "accepted", "duration_relation": "near"},
        {"site_key": "dmm", "verdict": "accepted", "duration_relation": "near"},
    ]
    assert _call(_BOTH, verdicts=verdicts, judgment=_judgment(witness_decision="discredited")) == {}


def test_strong_hint_conflict_gives_no_preference_but_a_weak_hint_is_ignored() -> None:
    clashing = SearchHint(year=2008)
    assert _call(_BOTH, hint=clashing) == {}
    assert _call(_BOTH, hint=SearchHint(year=2008, weak=True))
    assert _call(_BOTH, hint=SearchHint(year=2021))


def test_marked_snapshots_do_not_count() -> None:
    stale = _raw(r18dev__jp=_snap("ssis00497", _stale={"reason": "timeout"}), dmm=_snap(DMM_URL))
    assert _call(stale) == {}  # 过期的不算证据, 也不给偏好; 剩下 dmm 一个来源没有佐证
    marked = _raw(r18dev__jp=_snap("ssis00497", _identity={"state": "excluded"}), dmm=_snap(DMM_URL))
    assert _call(marked) == {}


@pytest.mark.parametrize(
    "negation",
    [
        {"identity_doubted": True},  # 身份审核待确认 / 用户确认是旧 NFO 那部 / 结案为只放行整理
        {"manual_external_ids": True},  # 第二层有人工写入 external_ids 的记录
        {"locked_fields": ["external_ids"]},
    ],
)
def test_negated_library_gives_no_preference(negation: dict[str, Any]) -> None:
    assert _call(_BOTH, **negation) == {}


def test_a_changed_external_id_or_a_fresh_site_is_skipped_only_for_that_site() -> None:
    changed = _call(_BOTH, external_ids={"r18dev:jp": "ssis00999"})
    assert set(changed) == {"dmm"}
    assert set(_call(_BOTH, external_ids={"r18dev:jp": "ssis00497"})) == {"dmm", "r18dev"}  # 与快照一致不算改过
    assert _call(_BOTH, fresh_sites=["dmm"]) == {}  # 被点名重刮的站不给偏好, 也不再给另一个站作证
    assert _call(_BOTH, fresh_sites=["r18dev:jp"]) == {}


@pytest.mark.parametrize(
    ("number", "variant", "cid", "years", "kept"),
    [
        ("SSIS-497", "", "ssis00497bod", (), False),  # 蓝光版 cid, 条目是普通版
        ("SSIS-497", "", "ssis00497v", (), False),  # 特典版 cid
        ("SSIS-497", "", "ssis00497so", (), False),  # 再版 (so / dod / re / rejo 一类后缀都不放行)
        ("SSIS-497", "", "ssis00497dod", (), False),
        ("SSIS-497", "", "ssis00497re", (), False),
        ("SSIS-497", "", "ssis00497rejo", (), False),
        ("SSIS-497", "", "ssis00498", (), False),  # 番号对不上
        ("SSIS-497-V", "", "ssis00497v", (), True),  # 条目自带特典后缀, cid 一致
        ("SSIS-497", "2008", "ssis00497", ("2021-05-01",), False),  # variant 年份与来源年份差很多
        ("SSIS-497", "2021", "ssis00497", ("2021-05-01",), True),
    ],
)
def test_the_cid_must_fit_the_number_and_the_variant(
    number: str, variant: str, cid: str, years: tuple[str, ...], kept: bool
) -> None:
    release = years[0] if years else "2021-05-01"
    raw = _raw(
        r18dev__jp=_snap(cid, release=release),
        dmm=_snap(f"https://www.dmm.co.jp/digital/videoa/-/detail/=/cid={cid}/", release=release),
    )
    assert bool(_call(raw, number=number, variant=variant)) is kept


def _review(status: IdentityReviewStatus, resolution: IdentityResolution | None = None) -> IdentityReview:
    return IdentityReview(
        media_file_id=1, kind=IdentityReviewKind.NFO, metadata_id=1, status=status, resolution=resolution
    )


@pytest.mark.parametrize(
    ("reviews", "doubted"),
    [
        ([], False),
        ([_review(IdentityReviewStatus.PENDING)], True),
        ([_review(IdentityReviewStatus.RESOLVED, IdentityResolution.NFO)], True),
        ([_review(IdentityReviewStatus.RESOLVED, IdentityResolution.ONLINE)], False),
        ([_review(IdentityReviewStatus.RESOLVED, IdentityResolution.CONFIRMED)], True),  # 只放行整理, 不是判定
        ([_review(IdentityReviewStatus.RESOLVED, IdentityResolution.RECHECKED)], False),
        ([_review(IdentityReviewStatus.RESOLVED)], True),  # 结案却没写结论: 保守当有疑问
    ],
)
def test_identity_reviews_that_doubt_the_library_film(reviews: list[IdentityReview], doubted: bool) -> None:
    assert _doubted(reviews) is doubted


@pytest.mark.parametrize("kind", ["bluray", "rental", "special", "remaster", "reissue", "packaging", "split"])
def test_a_snapshot_marked_with_a_non_standard_edition_gives_no_preference(kind: str) -> None:
    """只靠标题认出的蓝光等: cid 看不出来, 但快照自己标了版次."""
    raw = _raw(r18dev__jp=_snap("ssis00497", edition={"kind": kind, "product_id": "ssis00497"}), dmm=_snap(DMM_URL))
    assert "r18dev" not in _call(raw)
    standard = _raw(
        r18dev__jp=_snap("ssis00497", edition={"kind": "standard", "product_id": "ssis00497"}), dmm=_snap(DMM_URL)
    )
    assert set(_call(standard)) == {"r18dev", "dmm"}


def test_a_special_number_accepts_a_special_edition_snapshot() -> None:
    raw = _raw(
        r18dev__jp=_snap("ssis00497v", edition={"kind": "special", "product_id": "ssis00497v"}),
        dmm=_snap("https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=ssis00497v/"),
    )
    assert set(_call(raw, number="SSIS-497-V")) == {"r18dev", "dmm"}


def test_a_physical_page_is_evidence_but_never_the_pinned_preference() -> None:
    """通販页钉住后配信页再也合并不进来 (配信页可能只是当时请求失败): 通販页只给多源一致作证, 偏好不给 dmm."""
    mono = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=ssis00497/"
    found = _call(_raw(r18dev__jp=_snap("ssis00497"), dmm=_snap(mono)))
    assert set(found) == {"r18dev"}
