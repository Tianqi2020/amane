"""(fork) 文件片长与标题已经证明是哪部片时, 身份存疑不请人看; 全部用合成数据."""

from __future__ import annotations

from typing import Any

from amane.aggregate.identity_corroboration import corroborating_sites
from amane.handlers.identity import source_identity_finding

TITLE = "架空の作品タイトルその一番目の話"


def _snap(runtime: int, title: str = TITLE, **extra: Any) -> dict[str, Any]:
    return {"number": "ZZZ-001", "title": title, "runtime": runtime, **extra}


def test_two_groups_matching_file_and_title_prove_the_film() -> None:
    raw = {"dmm": _snap(190), "mgstage": _snap(210), "javbus": _snap(210), "prestige": _snap(190, "短い題")}
    assert corroborating_sites(raw, {"prestige"}, 214 * 60) == []  # 被点名的站没被挡、标题又不同
    raw["prestige"]["_identity"] = {"state": "demoted"}
    assert corroborating_sites(raw, {"prestige"}, 214 * 60) == ["javbus", "mgstage"]


def test_one_official_source_is_enough_and_one_other_is_not() -> None:
    other = _snap(131, "まったく別の架空作品の題名です", _identity={"state": "held"})
    assert corroborating_sites({"r18dev:jp": _snap(114), "javbus": other}, {"javbus"}, 114.3 * 60) == ["r18dev"]
    assert corroborating_sites({"javdb": _snap(114), "javbus": other}, {"javbus"}, 114.3 * 60) == []


def test_runtime_far_from_every_source_proves_nothing() -> None:
    assert corroborating_sites({"dmm": _snap(200), "mgstage": _snap(200)}, set(), 236 * 60) == []


def test_dispute_without_dimensions_still_names_both_sides() -> None:
    finding = source_identity_finding([{"site": "prestige", "conflicts_with": [], "dimensions": []}], 100.0)
    assert finding is not None
    assert "prestige 与 其余来源 不是同一部 (可比的信息不够, 核对不上)" in finding.reason
