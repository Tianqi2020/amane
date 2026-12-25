"""(fork) 改回设置: 删不掉的项要说出来, 整理的暂停不去掉, 和暂停 / 放行不互相冲掉."""

from amane.api.support.config_history import Revert, keep_holds, plan_revert, unapplied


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
