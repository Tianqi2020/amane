"""(fork) 改回设置: 删不掉的项要说出来, 整理的暂停不去掉, 和暂停 / 放行不互相冲掉."""

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import pytest

from amane.api.routes.config import save_config_patch
from amane.api.routes.tasks import _set_held_types
from amane.api.support.config_history import Revert, config_lock, keep_holds, plan_revert, unapplied
from amane.db.models import TaskType


def test_reverting_an_added_entry_that_cannot_be_removed_is_reported() -> None:
    plan = plan_revert([{"path": ["plugins", "x"], "after": {"on": True}}], {"plugins": {"x": {"on": True}}})
    assert plan.reverted == 1

    unapplied(plan, {"plugins": {"x": {"on": True}}})  # 保存时按键合并, 条目还在

    assert plan.reverted == 0
    assert plan.skipped


def test_applied_revert_is_not_reported() -> None:
    plan = plan_revert([{"path": ["a", "b"], "before": 1, "after": 2}], {"a": {"b": 2}})

    unapplied(plan, {"a": {"b": 1}})

    assert (plan.reverted, plan.skipped) == (1, [])


def test_reverting_a_whole_section_keeps_organize_held() -> None:
    old = {"held_types": [], "n": 1}
    now = {"held_types": ["organize"], "n": 2}
    plan: Revert = plan_revert([{"path": ["worker"], "before": old, "after": now}], {"worker": now})

    assert plan.patch["worker"]["held_types"] == ["organize"]


def test_holds_added_while_saving_are_kept() -> None:
    patch = {"worker": {"held_types": ["organize"]}}

    keep_holds(patch, ["organize"], ["organize", "scrape"])

    assert patch["worker"]["held_types"] == ["organize", "scrape"]


@pytest.mark.asyncio
async def test_hold_and_save_wait_for_a_revert_in_progress() -> None:
    updates: list[object] = []

    class Config:  # 锁按设置对象分: 需要能弱引用
        hot = SimpleNamespace(worker=SimpleNamespace(held_types=["organize"]))

        def update(self, patch: object) -> None:
            updates.append(patch)

    config = Config()

    async with config_lock(config):
        hold = asyncio.create_task(_set_held_types(cast("Any", config), [TaskType.SCRAPE], hold=True))
        nothing = cast("Any", None)
        save = asyncio.create_task(save_config_patch({}, cast("Any", config), nothing, nothing))
        for _ in range(5):
            await asyncio.sleep(0)
        assert not hold.done() and not save.done() and updates == []
        save.cancel()

    await hold
    assert updates == [{"worker": {"held_types": ["organize", "scrape"]}}]
    with pytest.raises(asyncio.CancelledError):
        await save
