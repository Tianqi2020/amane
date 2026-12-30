"""(fork, Q336) 记录底座: ``record_judgment`` 在同一事务里算前后差写 ``cast_changes``, 触发推导, 自检两项."""

from collections.abc import AsyncGenerator
from dataclasses import replace
from pathlib import Path
from typing import Any

import aiosqlite
import pytest
import pytest_asyncio

from amane import failures, operator_context
from amane.lineage import cast_changes as cc
from amane.lineage import runtime
from amane.lineage.cast_changes import CastChange, CastMember, CastTrigger, CastWrite, ChangeKind, Reason, TriggerKind
from amane.lineage.rows import value_row
from amane.lineage.store import LineageStore
from amane.lineage.trace import selfcheck
from amane.lineage.trigger import TaskInfo, load_runs, resolve_trigger, trigger_for_origin

NUMBER = "ABC-001"


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncGenerator[LineageStore]:
    s = LineageStore(tmp_path / "lineage.db")
    runtime.set_store(s)
    yield s
    runtime.set_store(None)
    await s.close()


def _members(*names: str) -> list[CastMember]:
    return [CastMember(n) for n in names]


async def _judge(store: LineageStore, names: list[str], cast: CastWrite | None) -> int:
    values = [value_row("actors", i, None, name, origin="site", task_id=1) for i, name in enumerate(names)]
    return await store.record_judgment(
        {"metadata_id": 5, "number": NUMBER, "variant": "", "task_id": 1},
        [],
        values,
        source="scrape",
        cast=cast,
    )


async def _changes(store: LineageStore) -> list[cc.CastChangeRow]:
    return await cc.list_for_movie(await store.connection(), 5)


@pytest.mark.asyncio
async def test_one_added_and_one_removed_make_two_rows_anchored_on_the_new_values(store: LineageStore) -> None:
    await _judge(store, ["甲", "乙"], None)
    trigger = CastTrigger(kind=TriggerKind.SCRAPE, task_id=9)
    judgment = await _judge(store, ["甲", "丙"], CastWrite(after=_members("甲", "丙"), trigger=trigger))

    added, removed = [r.change for r in await _changes(store)]
    assert (added.change, added.person) == (ChangeKind.ADDED, "丙")
    assert (removed.change, removed.person) == (ChangeKind.REMOVED, "乙")
    assert added.before_list == ("甲", "乙") and added.after_list == ("甲", "丙")
    rows = await store.rows("field_values", {"number": NUMBER, "field": "actors"})
    first = min(r["id"] for r in rows)
    assert added.anchor == removed.anchor == cc.values_anchor(first)
    assert added.judgment_id == judgment and added.task_id == 1 and added.occurred_at == rows[0]["created_at"]
    assert added.triggered_by == trigger and added.source == "scrape" and added.decided_by == "system"
    assert added.reason is Reason.UNEXPLAINED and added.reason_text


@pytest.mark.asyncio
async def test_emptied_list_is_anchored_on_the_superseded_rows(store: LineageStore) -> None:
    await _judge(store, ["甲"], None)
    old = min(r["id"] for r in await store.rows("field_values", {"number": NUMBER, "field": "actors"}))
    await _judge(store, [], CastWrite(after=_members()))
    [row] = await _changes(store)
    assert row.change.change is ChangeKind.REMOVED and row.change.anchor == cc.emptied_anchor(old)


@pytest.mark.asyncio
async def test_given_before_list_wins_over_stored_rows(store: LineageStore) -> None:
    await _judge(store, ["甲"], None)
    await _judge(store, ["甲"], CastWrite(after=[CastMember("甲", 3)], before=[CastMember("乙", 4)]))
    assert [(r.change.change, r.change.person, r.change.actor_id) for r in await _changes(store)] == [
        (ChangeKind.ADDED, "甲", 3),
        (ChangeKind.REMOVED, "乙", 4),
    ]


@pytest.mark.asyncio
async def test_annotate_fills_the_reason(store: LineageStore) -> None:
    def explain(changes: Any) -> list[CastChange]:
        return [replace(c, reason=Reason.SINGLE_SOURCE, reason_text="说明") for c in changes]

    await _judge(store, ["甲"], CastWrite(after=_members("甲"), annotate=explain))
    [row] = await _changes(store)
    assert (row.change.reason, row.change.reason_text) == (Reason.SINGLE_SOURCE, "说明")


@pytest.mark.asyncio
async def test_annotate_failure_still_writes(store: LineageStore, monkeypatch: pytest.MonkeyPatch) -> None:
    lost: list[str] = []
    monkeypatch.setattr(failures, "lost", lambda key, *a, **k: lost.append(key))

    def boom(_changes: Any) -> list[CastChange]:
        raise RuntimeError("x")

    await _judge(store, ["甲"], CastWrite(after=_members("甲"), annotate=boom))
    [row] = await _changes(store)
    assert row.change.reason is Reason.UNEXPLAINED
    assert lost == ["lineage_cast_explain"]


@pytest.mark.asyncio
async def test_failed_cast_write_keeps_the_judgment(store: LineageStore, monkeypatch: pytest.MonkeyPatch) -> None:
    lost: list[str] = []
    monkeypatch.setattr(failures, "lost", lambda key, *a, **k: lost.append(key))

    async def boom(*_a: Any, **_k: Any) -> None:
        raise aiosqlite.OperationalError("disk")

    monkeypatch.setattr(cc, "record_cast_changes", boom)
    await _judge(store, ["甲"], CastWrite(after=_members("甲")))
    assert len(await store.rows("field_values", {"number": NUMBER, "field": "actors"})) == 1
    assert await _changes(store) == []
    assert lost == ["lineage_cast"]


@pytest.mark.asyncio
async def test_read_only_store_does_not_create_the_tables(tmp_path: Path) -> None:
    path = tmp_path / "ro.db"
    async with aiosqlite.connect(path) as conn:
        await conn.execute("CREATE TABLE x (a)")
        await conn.commit()
    reader = LineageStore(path, read_only=True)
    conn = await reader.connection()
    async with conn.execute("SELECT name FROM sqlite_master WHERE name = ?", (cc.CAST_CHANGES,)) as cur:
        assert await cur.fetchone() is None
    assert await cc.list_for_movie(conn, 5) == []
    await reader.close()


@pytest.mark.asyncio
async def test_record_cast_changes_goes_through_the_store(store: LineageStore) -> None:
    change = CastChange(
        metadata_id=5,
        number=NUMBER,
        change=ChangeKind.COSTAR_STATUS,
        person="甲",
        person_key=cc.person_key("甲"),
        anchor="a",
        source="costar",
    )
    await runtime.record_cast_changes([change])
    assert [r.change.person for r in await _changes(store)] == ["甲"]


@pytest.mark.asyncio
async def test_selfcheck_reports_missed_changes_and_counts_unexplained(store: LineageStore) -> None:
    await _judge(store, ["甲"], CastWrite(after=_members("甲")))
    current = {"number": NUMBER, "variant": "", "lineage_judgment_id": 1, "actors": ["甲"]}
    kinds = {i.kind for i in await selfcheck(store, [current])}
    assert "unexplained" in kinds and "cast_change_missing" not in kinds
    drifted = await selfcheck(store, [{**current, "actors": ["甲", "乙"]}])
    assert "cast_change_missing" in {i.kind for i in drifted}
    # 没有改动记录的片不比
    other = {**current, "number": "ZZZ-9", "actors": ["丙"]}
    assert "cast_change_missing" not in {i.kind for i in await selfcheck(store, [other])}


# --------------------------------------------------------------------------------------------------------------------
# 触发
# --------------------------------------------------------------------------------------------------------------------


def _task(task_id: int, kind: str = "scrape", **extra: Any) -> TaskInfo:
    return TaskInfo(id=task_id, type=kind, payload=extra.pop("payload", {}), **extra)


def test_resolve_offline_is_adopt() -> None:
    tasks = {
        1: _task(1, "recompute", result={"run_id": "r1"}, root_task_id=1),
        2: _task(2, payload={"offline": True}, root_task_id=1),
    }
    trigger = resolve_trigger(2, tasks=tasks, runs={"r1": {}})
    assert (trigger.kind, trigger.run_id, trigger.root_task_id) == (TriggerKind.ADOPT, "r1", 1)


def test_resolve_rule_ids_make_a_rule_rerun() -> None:
    tasks = {2: _task(2, payload={"offline": True, "adopt_run_id": "r1"})}
    trigger = resolve_trigger(2, tasks=tasks, runs={"r1": {"rule_change_ids": ["PR1"]}}, reruns={"r1": ["PR2", "PR1"]})
    assert trigger.kind is TriggerKind.RULE_RERUN and trigger.rule_change_ids == ("PR1", "PR2")


def test_resolve_finds_the_recompute_in_the_same_group() -> None:
    tasks = {
        1: _task(1, "recompute", result={"result": {"run_id": "g1"}}, group_id=7),
        5: _task(5, payload={"offline": True}, group_id=7),
    }
    assert resolve_trigger(5, tasks=tasks).run_id == "g1"


def test_resolve_plain_and_missing_tasks() -> None:
    assert resolve_trigger(3, tasks={3: _task(3)}).kind is TriggerKind.SCRAPE
    missing = resolve_trigger(99, tasks={})
    assert (missing.kind, missing.task_id, missing.run_id) == (TriggerKind.SCRAPE, 99, None)
    manual = resolve_trigger(99, tasks={}, source="write_fields")
    assert manual.kind is TriggerKind.MANUAL and manual.refs == {"origin": "write_fields"}


def test_trigger_for_origin_kinds() -> None:
    assert trigger_for_origin("facet_rewrite").kind is TriggerKind.ACTOR_RENAME
    assert trigger_for_origin("costar_decision").kind is TriggerKind.COSTAR_DECISION
    assert trigger_for_origin("rejudge").kind is TriggerKind.REJUDGE
    other = trigger_for_origin("upsert", refs={"a": 1})
    assert other.kind is TriggerKind.OTHER and other.refs == {"a": 1, "origin": "upsert"}


@pytest.mark.asyncio
async def test_load_runs_reads_current_params(store: LineageStore, tmp_path: Path) -> None:
    conn = await store.connection()
    await conn.execute(
        "INSERT INTO recompute_runs (run_id, scope, params, state, created_at, code_version, source) "
        "VALUES ('r1', 'all', '{\"rule_change_ids\": [\"PR1\"]}', 'done', 't', 'v', 's')"
    )
    await conn.commit()
    assert await load_runs(store, ["r1", "r2", ""]) == {"r1": {"rule_change_ids": ["PR1"]}}
    assert await load_runs(LineageStore(tmp_path / "none.db"), ["r1"]) == {}


def test_approval_is_bound_to_the_request() -> None:
    with operator_context.as_operator("api:t", "用户同意改名"):
        assert operator_context.current_approval() == "用户同意改名"
    assert operator_context.current_approval() is None


def test_trigger_for_origin_picks_up_the_request_approval() -> None:
    """共演待审的调用方只给操作人, 原话从请求上下文补."""
    with operator_context.as_operator("api:t", "用户同意采纳"):
        assert trigger_for_origin("costar_decision", operator="api:t").approval == "用户同意采纳"
        assert trigger_for_origin("costar_decision", approval="另给的").approval == "另给的"
    assert trigger_for_origin("costar_decision").approval is None
