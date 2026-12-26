"""(fork) 整理清单分页只翻这一页, 版本识别按文字缓存: 结果与原来相同."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.api.models.cloud115 import Cloud115PlanItem, Cloud115PlanReason, Cloud115PlanView
from amane.api.routes import cloud115 as routes
from amane.cloud115.classify import JunkHit, JunkRule
from amane.cloud115.plan import Blocked, Cloud115PlanKind, DeleteStep, MoveStep, Plan
from amane.cloud115.scope import Scope
from amane.cloud115.versions import Versions
from amane.config.manager import Cloud115Config

from .fake import file_row

if TYPE_CHECKING:
    from amane.api.routes.cloud115 import _Lookup

CONFIG = Cloud115Config.model_validate(
    {
        "include_paths": ["/片"],
        "crack_models": [{"name": "L2DX"}],
        "folder_rules": [{"path": "/片/a", "version": "DMM"}],
    }
)


def _plan() -> Plan:
    plan = Plan()
    for i in range(7):
        row = file_row(f"d{i}", f"/片/a/ZZT-{i:03}.url")
        keeper = file_row(f"k{i}", f"/片/b/ZZT-{i:03}.mp4")
        plan.deletes.append(DeleteStep(Cloud115PlanKind.JUNK, row, junk=JunkHit(JunkRule.EXTENSION, ".url")))
        plan.deletes.append(DeleteStep(Cloud115PlanKind.IDENTICAL, row, keeper=keeper, in_pack=i % 2 == 0))
    for i, kind in enumerate([*Cloud115PlanKind] * 3):
        row = file_row(f"m{i}", f"/片/DMM/ZZT-{i:03}_{'破解' if i % 2 else 'x'}.mp4")
        plan.moves.append(MoveStep(kind, row, "ZZT-001", ("A",), f"{i}.mp4"))
        plan.blocked.append(Blocked(row, f"/t/{i}"))
    return plan


def _lookup() -> _Lookup:
    return routes._Lookup(
        films={}, scope=Scope.from_config(CONFIG), versions=Versions.from_config(CONFIG), marks={}, checked=set()
    )


def _all_items(plan: Plan, view: Cloud115PlanView, lookup: _Lookup) -> list[Cloud115PlanItem]:
    """改动前: 整张清单都翻成界面条目, 再切片."""
    if view is Cloud115PlanView.BLOCKED:
        return [
            Cloud115PlanItem(
                file=routes._item(e.file, lookup), reason=Cloud115PlanReason.OCCUPIED, target_path=e.target_path
            )
            for e in plan.blocked
        ]
    kind = Cloud115PlanKind(view.value)
    items = [routes._delete_item(step, lookup) for step in plan.deletes if step.kind is kind]
    reason = Cloud115PlanReason.RENAME if kind is Cloud115PlanKind.NUMBER_PACKS else Cloud115PlanReason.ORGANIZE
    items.extend(
        Cloud115PlanItem(file=routes._item(step.file, lookup), reason=reason, target_path=step.target_path)
        for step in plan.moves
        if step.kind is kind
    )
    return items


@pytest.mark.parametrize("view", list(Cloud115PlanView))
def test_a_page_equals_the_slice_of_everything(view: Cloud115PlanView, monkeypatch: pytest.MonkeyPatch) -> None:
    plan, lookup = _plan(), _lookup()
    everything = _all_items(plan, view, lookup)
    built: list[str] = []
    item = routes._item
    monkeypatch.setattr(routes, "_item", lambda row, lk: built.append(row.id) or item(row, lk))
    for offset in (0, 1, 3, 6, 7, 100):
        for limit in (1, 3, 500):
            built.clear()
            page, total = routes._plan_items(plan, view, lookup, offset, limit)
            assert (page, total) == (everything[offset : offset + limit], len(everything))
            assert len(built) == len(page)


def test_cached_word_matching_answers_like_uncached() -> None:
    versions = Versions.from_config(CONFIG)
    texts = ["DMM", "原版 - DMM官方", "dmm", "L2DX 破解", "破解", "DMM 或 ISO", "nothing", "无广告水印版 - JavBus磁链"]
    groups = [versions._entries.values(), versions._cracks, versions._contents]
    for _ in range(2):
        for text in texts:
            for group in groups:
                assert versions._by_words(text, group) == versions._match_words(text.casefold(), tuple(group))
