"""库里已核实的 content_id (``handlers/preferred_content_id``): 对得上番号 / 版次、有核实依据、没被否定才给偏好."""

from collections.abc import Mapping
from typing import Any

import pytest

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
    site_key: str, snap: Mapping[str, Any], verdict: str = "accepted", relation: str = "match"
) -> dict[str, Any]:
    return {
        "site_key": site_key,
        "verdict": verdict,
        "duration_relation": relation,
        "payload_sha256": payload_sha256(snap),
    }


_BOTH = _raw(r18dev__jp=_snap("ssis00497"), dmm=_snap(DMM_URL))


def test_two_sources_pointing_at_the_same_cid_verify_both_sites() -> None:
    found = _call(_BOTH)
    assert found == {
        "dmm": VerifiedId("ssis00497", BASIS_MULTI_SOURCE),
        "r18dev": VerifiedId("ssis00497", BASIS_MULTI_SOURCE),
    }


def test_one_source_alone_has_no_evidence_but_an_identity_match_is() -> None:
    raw = _raw(r18dev__jp=_snap("ssis00497"))
    assert _call(raw) == {}
    snap = raw["r18dev:jp"]
    assert _call(raw, verdicts=[_verdict("r18dev:jp", snap)]) == {"r18dev": VerifiedId("ssis00497", BASIS_IDENTITY)}
    assert _call(raw, verdicts=[_verdict("r18dev:jp", snap, "released")]) == {
        "r18dev": VerifiedId("ssis00497", BASIS_IDENTITY)
    }


@pytest.mark.parametrize(
    "verdict",
    [
        {"verdict": "accepted", "duration_relation": "near"},  # 只是片长接近, 不算判过同一部
        {"verdict": "accepted", "duration_relation": "none"},
        {"verdict": "accepted", "duration_relation": "match", "payload_sha256": "someone-else"},  # 结论针对的是别的内容
    ],
)
def test_weak_or_stale_identity_verdicts_are_not_evidence(verdict: dict[str, Any]) -> None:
    raw = _raw(r18dev__jp=_snap("ssis00497"))
    assert _call(raw, verdicts=[{**_verdict("r18dev:jp", raw["r18dev:jp"]), **verdict}]) == {}


def test_the_two_languages_of_one_site_are_one_source() -> None:
    raw = _raw(r18dev__jp=_snap("ssis00497"), r18dev__zh_cn=_snap("ssis00497"))
    assert _call(raw) == {}
    assert _call(_raw(r18dev__jp=_snap("ssis00497"), r18dev__zh_cn=_snap("ssis00498"))) == {}  # 自己都不一致


@pytest.mark.parametrize("doubt", ["excluded", "held", "disputed", "demoted"])
def test_a_site_doubted_by_the_identity_check_is_not_preferred(doubt: str) -> None:
    found = _call(_BOTH, verdicts=[{"site_key": "r18dev:jp", "verdict": doubt}])
    assert "r18dev" not in found


def test_marked_snapshots_do_not_count() -> None:
    stale = _raw(r18dev__jp=_snap("ssis00497", _stale={"reason": "timeout"}), dmm=_snap(DMM_URL))
    assert _call(stale) == {}  # 过期的不算证据, 也不给偏好; 剩下 dmm 一个来源没有佐证
    marked = _raw(r18dev__jp=_snap("ssis00497", _identity={"state": "excluded"}), dmm=_snap(DMM_URL))
    assert _call(marked) == {}


@pytest.mark.parametrize(
    "negation",
    [
        {"identity_doubted": True},  # 身份审核待确认 / 用户确认是旧 NFO 那部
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
    assert set(_call(_BOTH, fresh_sites=["dmm"])) == {"r18dev"}
    assert set(_call(_BOTH, fresh_sites=["r18dev:jp"])) == {"dmm"}


@pytest.mark.parametrize(
    ("number", "variant", "cid", "years", "kept"),
    [
        ("SSIS-497", "", "ssis00497bod", (), False),  # 蓝光版 cid, 条目是普通版
        ("SSIS-497", "", "ssis00497v", (), False),  # 特典版 cid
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
        ([_review(IdentityReviewStatus.RESOLVED, IdentityResolution.CONFIRMED)], False),
    ],
)
def test_identity_reviews_that_doubt_the_library_film(reviews: list[IdentityReview], doubted: bool) -> None:
    assert _doubted(reviews) is doubted
