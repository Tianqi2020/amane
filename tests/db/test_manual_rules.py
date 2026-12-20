"""(fork) 手动分类规则按比对键认写法; 自动规则跟着手动别名保持一跳."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.db.facet_rules import RuleEntry, resolve_name
from amane.db.models import FacetKind, FacetRule, FacetRuleAction, FacetRuleOrigin
from amane.db.repos.facet_helpers import load_rules_for_names
from amane.db.repos.manual_rules import (
    VIA_MANUAL_KEY,
    entries_by_key,
    redirect_through_manual,
    with_key_matches,
)

if TYPE_CHECKING:
    from amane.db.repository import Repository

ALIAS, BLOCK = FacetRuleAction.ALIAS, FacetRuleAction.BLOCK


def _alias(target: str) -> RuleEntry:
    return RuleEntry(action=ALIAS, target_name=target)


@pytest.mark.parametrize(
    ("rules", "expected"),
    [
        ({"Vivid": _alias("VIVID（ドリームチケット）")}, {"vivid": _alias("VIVID（ドリームチケット）")}),
        # 同键两条、去向相同: 留下
        ({"Vivid": _alias("V"), "ＶＩＶＩＤ": _alias("V")}, {"vivid": _alias("V")}),
        # 同键两条、去向不同: 谁也不认
        ({"Vivid": _alias("V1"), "VIVID": _alias("V2")}, {}),
        # 剔除只认精确来源名, 不进键表
        ({"Vivid": _alias("V1"), "VIVID": RuleEntry(action=BLOCK)}, {"vivid": _alias("V1")}),
        ({"Gone": RuleEntry(action=BLOCK)}, {}),
        ({}, {}),
    ],
)
def test_entries_by_key(rules: dict[str, RuleEntry], expected: dict[str, RuleEntry]) -> None:
    assert entries_by_key(rules) == expected


@pytest.mark.parametrize(
    ("name", "exact", "expected"),
    [
        ("VIVID", {}, "VIVID（ドリームチケット）"),  # 大小写不同
        ("ＶＩＶＩＤ", {}, "VIVID（ドリームチケット）"),  # 全角
        ("VIVID", {"VIVID": _alias("別の名")}, "別の名"),  # 精确规则优先
        ("ViViD Color", {}, "ViViD Color"),  # 键不同: 不套
        ("", {}, ""),
    ],
)
def test_with_key_matches(name: str, exact: dict[str, RuleEntry], expected: str) -> None:
    manual = {FacetKind.PUBLISHER: entries_by_key({"Vivid": _alias("VIVID（ドリームチケット）")})}
    rules = {FacetKind.PUBLISHER: exact}
    out = with_key_matches(rules, {FacetKind.PUBLISHER: [name]}, manual)
    assert (resolve_name(name, out[FacetKind.PUBLISHER]) if name else "") == expected
    assert rules == {FacetKind.PUBLISHER: exact}  # 不改传入的表


def _manual(source: str, action: FacetRuleAction, target: str | None) -> FacetRule:
    return FacetRule(kind=FacetKind.PUBLISHER, source_name=source, action=action, target_name=target)


@pytest.mark.parametrize(
    ("desired", "manual", "expected"),
    [
        # 目标有手动别名: 改指, 依据记原目标
        (
            {"All-Japan": ("全日本", {"ids": [1]})},
            {"全日本": _manual("全日本", ALIAS, "全日本/妄想族")},
            {"All-Japan": ("全日本/妄想族", {"ids": [1], VIA_MANUAL_KEY: "全日本"})},
        ),
        # 改指后指回自己: 不写
        ({"A": ("B", {})}, {"B": _manual("B", ALIAS, "A")}, {}),
        # 目标的手动规则是 block: 不改 (读取时本就收敛成 block)
        ({"A": ("B", {})}, {"B": _manual("B", BLOCK, None)}, {"A": ("B", {})}),
        # 目标没有手动规则
        ({"A": ("B", {})}, {"C": _manual("C", ALIAS, "D")}, {"A": ("B", {})}),
    ],
)
def test_redirect_through_manual(
    desired: dict[str, tuple[str, dict[str, Any]]],
    manual: dict[str, FacetRule],
    expected: dict[str, tuple[str, dict[str, Any]]],
) -> None:
    assert redirect_through_manual(desired, manual) == expected


async def _add(repo: Repository, *rules: FacetRule) -> None:
    async with repo._write_session() as session:
        for rule in rules:
            session.add(rule)
        await session.commit()


@pytest.mark.asyncio
async def test_targeted_load_matches_manual_rule_by_key(repo: Repository) -> None:
    await _add(
        repo,
        _manual("Vivid", ALIAS, "VIVID（ドリームチケット）"),
        FacetRule(
            kind=FacetKind.PUBLISHER,
            source_name="vivid!",
            action=ALIAS,
            target_name="自動",
            origin=FacetRuleOrigin.R18DEV,
        ),
    )
    async with repo._session() as session:
        rules = await load_rules_for_names(session, {FacetKind.PUBLISHER: ["VIVID", "Vivid", "vivid!", "無関係"]})
    table = rules[FacetKind.PUBLISHER]
    assert resolve_name("VIVID", table) == "VIVID（ドリームチケット）"  # 只差大小写: 按手动规则
    assert resolve_name("Vivid", table) == "VIVID（ドリームチケット）"
    assert resolve_name("vivid!", table) == "自動"  # 精确命中的自动规则不受影响
    assert "無関係" not in table


@pytest.mark.asyncio
async def test_written_value_is_folded_by_manual_rule_key(repo: Repository) -> None:
    """写库路径 (不经聚合取值的值, 如证据补位 / 手动填写) 同样按比对键套手动规则."""
    await _add(repo, _manual("Vivid", ALIAS, "VIVID（ドリームチケット）"))
    await repo.upsert_metadata("VDD-001", publisher="VIVID")
    meta = await repo.get_metadata_by_number("VDD-001")
    assert meta is not None and meta.publisher == "VIVID（ドリームチケット）"


@pytest.mark.asyncio
async def test_auto_rules_follow_manual_alias_to_stay_single_hop(repo: Repository) -> None:
    await _add(repo, _manual("全日本カメコ協同組合", ALIAS, "全日本カメコ協同組合/妄想族"))
    await repo.replace_auto_rules(
        FacetKind.PUBLISHER,
        {"All-Japan Amateur Photographers Union": ("全日本カメコ協同組合", {"table": "derived_label", "ids": [7]})},
    )
    auto = await repo.list_auto_rules(FacetKind.PUBLISHER)
    target, evidence = auto["All-Japan Amateur Photographers Union"]
    assert target == "全日本カメコ協同組合/妄想族"
    assert evidence is not None and evidence[VIA_MANUAL_KEY] == "全日本カメコ協同組合"
    # 同样的输入再跑一次: 没有改动
    diff = await repo.replace_auto_rules(
        FacetKind.PUBLISHER,
        {"All-Japan Amateur Photographers Union": ("全日本カメコ協同組合", {"table": "derived_label", "ids": [7]})},
    )
    assert (diff.added, diff.changed, diff.removed) == ((), (), ())
