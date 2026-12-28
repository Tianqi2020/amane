"""撤回一次「同步片商 / 厂牌名」(Q168): 先预演再执行, 逐片按第二层记录改回, 规则恢复原状, 撤回后的同步跳过涉及的牌子. r18dev 一律用假数据."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
import pytest_asyncio
from sqlmodel import col, select

from amane.config import HotSettings
from amane.db.locked_skip_models import FacetLockedSkip
from amane.db.models import FacetKind, FacetRuleChange, Task, TaskStatus, TaskType
from amane.enums import MetadataField
from amane.handlers import FacetNamesSyncHandler, FacetNamesSyncPayload
from amane.lineage import runtime as lineage_runtime
from amane.lineage.store import LineageStore
from amane.observability.recorder import _task_id_ctx
from tests.handlers.test_facet_names_by_film import _set_raw
from tests.handlers.test_facet_names_sync import LABELS, MAKERS, FakeR18, _handler, _names, _rules

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def lineage(tmp_path: Path) -> AsyncGenerator[LineageStore]:
    store = LineageStore(tmp_path / "lineage.db")
    lineage_runtime.set_store(store)
    yield store
    lineage_runtime.set_store(None)
    await store.close()


async def _task(repo: Repository, handler: FacetNamesSyncHandler, **payload: Any) -> Any:
    """像调度器那样跑一次任务: 有任务行 (起止时间、状态) 和任务号上下文. 返回 (任务号, 结果, 成功?, 错误)."""
    body = FacetNamesSyncPayload(**payload)
    async with repo._write_session() as session:
        row = Task(
            type=TaskType.FACET_NAMES_SYNC,
            status=TaskStatus.RUNNING,
            payload=body.model_dump(mode="json"),
            started_at=datetime.now(UTC),
        )
        session.add(row)
        await session.commit()
        await session.refresh(row)
    assert row.id is not None
    token = _task_id_ctx.set(row.id)
    try:
        outcome = await handler.handle(body)
    finally:
        _task_id_ctx.reset(token)
    async with repo._write_session() as session:
        stored = await session.get(Task, row.id)
        assert stored is not None
        stored.status = TaskStatus.DONE if outcome.success else TaskStatus.FAILED
        stored.finished_at = datetime.now(UTC)
        session.add(stored)
        await session.commit()
    return row.id, outcome.result, outcome.success, outcome.error


async def _setup(repo: Repository, tmp_path: Path) -> tuple[FacetNamesSyncHandler, FakeR18]:
    """库里有三部「マックスエー」(改名后是 Max A)、一部本来就叫 Max A 的、一部エスワン."""
    await repo.upsert_metadata("MAX-1", studio="マックスエー")
    await repo.upsert_metadata("MAX-2", studio="マックスエー")
    await repo.upsert_metadata("MAX-3", studio="マックスエー")
    await repo.upsert_metadata("MAX-9", studio="Max A")
    await repo.upsert_metadata("S1-1", studio="エスワン")
    r18 = FakeR18(MAKERS, LABELS)
    return _handler(repo, r18, tmp_path), r18


async def test_dry_run_revert_changes_nothing_then_real_revert_restores_names_rules_and_marks_the_brands(
    repo: Repository, tmp_path: Path, lineage: LineageStore
) -> None:
    handler, _ = await _setup(repo, tmp_path)
    sync_id, sync_result, ok, _err = await _task(repo, handler)
    assert ok and sync_result.studio.entities_merged == 1
    assert await _names(repo, FacetKind.STUDIO) == {"Max A": 4, "S1 NO.1 STYLE": 1}
    rules_after_sync = await _rules(repo, FacetKind.STUDIO)
    assert "マックスエー" in rules_after_sync and "エスワン" in rules_after_sync
    # 同步写规则时记下了前后值 (带任务号).
    async with repo._session() as session:
        changes = (await session.exec(select(FacetRuleChange).where(col(FacetRuleChange.task_id) == sync_id))).all()
    assert {c.source_name for c in changes} >= {"マックスエー", "エスワン"} and {c.change for c in changes} == {
        "added",
        "run",
    }

    # 预演: 列出会改回的片与规则, 什么都不写.
    _id, preview, ok, _err = await _task(repo, handler, revert_task_id=sync_id, dry_run=True)
    assert ok and preview.revert is not None
    studio = preview.revert.studio
    assert studio.films_restored == 4 and studio.films_changed_since == 0
    assert sorted(f.number for f in studio.restored_items) == ["MAX-1", "MAX-2", "MAX-3", "S1-1"]
    assert {"マックスエー", "エスワン"} <= set(studio.rules_deleted)
    assert preview.revert.revert_ids == []
    assert await _names(repo, FacetKind.STUDIO) == {"Max A": 4, "S1 NO.1 STYLE": 1}
    assert await _rules(repo, FacetKind.STUDIO) == rules_after_sync
    assert await repo.list_reverts() == []

    # 真跑.
    _id, done, ok, error = await _task(repo, handler, revert_task_id=sync_id)
    assert ok, error
    assert done.revert is not None and done.revert.studio.films_restored == 4
    assert await _names(repo, FacetKind.STUDIO) == {"マックスエー": 3, "Max A": 1, "エスワン": 1}
    assert "マックスエー" not in await _rules(repo, FacetKind.STUDIO)
    assert "エスワン" not in await _rules(repo, FacetKind.STUDIO)
    # 撤回在第二层里查得到 (来源 facet_names_revert, 前值是同步写入的名字).
    row = (await lineage.rows("field_values", {"number": "S1-1", "field": "studio"}, current=False))[-1]
    assert (
        row["origin"] == "facet_names_revert"
        and row["value"] == '"エスワン"'
        and row["before_value"] == '"S1 NO.1 STYLE"'
    )
    # 被并掉的实体重建了, 同步写入的显示名实体 (没有片用了的 S1 NO.1 STYLE) 清掉.
    entities = {e.name for e in (await repo.list_facets(FacetKind.STUDIO, limit=100))[0]}
    assert {"マックスエー", "エスワン"} <= entities and "S1 NO.1 STYLE" not in entities
    # 标记写进库里了.
    [marker] = [m for m in await repo.list_reverts() if m.kind == FacetKind.STUDIO]
    assert marker.task_id == sync_id and marker.id in done.revert.revert_ids


async def test_films_changed_after_the_sync_are_left_alone_and_listed(
    repo: Repository, tmp_path: Path, lineage: LineageStore
) -> None:
    handler, _ = await _setup(repo, tmp_path)
    sync_id, _result, ok, _err = await _task(repo, handler)
    assert ok
    await _set_raw(repo, "MAX-2", "studio", "用户后来改的")  # 之后被别的程序 / 用户改过

    _id, preview, ok, _err = await _task(repo, handler, revert_task_id=sync_id, dry_run=True)
    assert ok and preview.revert is not None
    studio = preview.revert.studio
    assert studio.films_restored == 3 and studio.films_changed_since == 1
    assert [(f.number, f.current, f.written) for f in studio.changed_since_items] == [
        ("MAX-2", "用户后来改的", "Max A")
    ]

    _id, _done, ok, _err = await _task(repo, handler, revert_task_id=sync_id)
    assert ok
    names = await _names(repo, FacetKind.STUDIO)
    assert names["用户后来改的"] == 1 and names["マックスエー"] == 2  # 用户改的那部不动


async def test_sync_after_a_revert_does_not_redo_the_reverted_brands_but_other_brands_are_unaffected(
    repo: Repository, tmp_path: Path, lineage: LineageStore
) -> None:
    """撤回之后再跑同步: 那批牌子不动规则、不改名 (reverted_skip); 同牌子别的片不受影响; 没涉及的牌子照常处理; 清掉标记后又能处理."""
    handler, _r18 = await _setup(repo, tmp_path)
    sync_id, _result, ok, _err = await _task(repo, handler)
    assert ok
    await _task(repo, handler, revert_task_id=sync_id)
    after_revert = await _names(repo, FacetKind.STUDIO)
    assert after_revert == {"マックスエー": 3, "Max A": 1, "エスワン": 1}

    # 之后新刮的片 (同一个牌子、另一个牌子各一部).
    await repo.upsert_metadata("MAX-4", studio="マックスエー")
    await repo.upsert_metadata(
        "KMP-1", studio="ケイエムピー"
    )  # 撤回时没涉及的牌子 (r18dev 里有两个同名牌子: 本来就不处理)
    await repo.upsert_metadata("TW-1", studio="Twin A")

    _id, again, ok, _err = await _task(repo, handler)
    assert ok
    assert again.studio.reverted_skip_total >= 2  # マックスエー 牌子与 エスワン 牌子
    assert {tuple(b.names) for b in again.studio.reverted_skip} >= {
        ("マックスエー", "Max A"),
        ("エスワン", "S1 NO.1 STYLE"),
    }
    assert again.studio.rules_added == 0 and again.studio.entities_renamed == again.studio.entities_merged == 0
    names = await _names(repo, FacetKind.STUDIO)
    assert names["マックスエー"] == 4 and names["Max A"] == 1 and names["エスワン"] == 1  # 一部没动
    assert "マックスエー" not in await _rules(repo, FacetKind.STUDIO)
    assert again.studio.unmapped_reverted_skip >= 1

    # 清掉标记之后同步又能照常处理.
    for marker in await repo.list_reverts():
        assert await repo.clear_revert(marker.id or 0)
    _id, redo, ok, _err = await _task(repo, handler)
    assert ok and redo.studio.reverted_skip_total == 0
    assert (await _names(repo, FacetKind.STUDIO))["Max A"] == 5
    assert "マックスエー" in await _rules(repo, FacetKind.STUDIO)


async def test_revert_restores_changed_and_removed_rules(
    repo: Repository, tmp_path: Path, lineage: LineageStore
) -> None:
    """规则前值: 改过的改回、删掉的补回."""
    handler, _ = await _setup(repo, tmp_path)
    first_id, _r, ok, _e = await _task(repo, handler)
    assert ok
    before = await _rules(repo, FacetKind.STUDIO)
    assert before["マックスエー"][0] == "Max A"
    # 第二次同步: 片商改取日文名 (规则的目标变了), 并把エスワン排除 (规则被删).
    hot = HotSettings.model_validate(
        {"facet_names": {"studio_order": ["manual", "ja"], "exclude": {"studio": ["エスワン"]}}}
    )
    second = _handler(repo, FakeR18(MAKERS, LABELS), tmp_path, hot=hot)
    second_id, result, ok, _e = await _task(repo, second)
    assert ok and result.studio.rules_added >= 1 and result.studio.rules_removed >= 1
    async with repo._session() as session:
        kinds = {
            (c.source_name, c.change)
            for c in (
                await session.exec(select(FacetRuleChange).where(col(FacetRuleChange.task_id) == second_id))
            ).all()
        }
    assert ("Max A", "added") in kinds and ("マックスエー", "removed") in kinds
    assert ("エスワン", "removed") in kinds

    _id, done, ok, error = await _task(repo, handler, revert_task_id=second_id)
    assert ok, error
    assert done.revert is not None
    assert {"エスワン", "マックスエー"} <= set(done.revert.studio.rules_recreated)
    assert "Max A" in done.revert.studio.rules_deleted
    assert await _rules(repo, FacetKind.STUDIO) == before
    assert first_id < second_id


async def test_revert_of_an_old_task_without_rule_records_only_restores_names_and_leaves_rules_alone(
    repo: Repository, tmp_path: Path, lineage: LineageStore
) -> None:
    """旧版本跑的同步 (如 9896) 没有规则前后值记录、第二层记录也没有任务号: 按任务起止时间找片, 只改回名字, 不删也不改规则, 结果里写明「规则没有恢复」; 标记照打."""
    handler, _ = await _setup(repo, tmp_path)
    sync_id, _r, ok, _e = await _task(repo, handler)
    assert ok
    rules_after_sync = await _rules(repo, FacetKind.STUDIO)
    async with repo._write_session() as session:
        for change in (await session.exec(select(FacetRuleChange))).all():
            await session.delete(change)
        await session.commit()
    conn = await lineage.connection()
    await conn.execute("UPDATE field_values SET task_id = NULL")
    await conn.commit()

    _id, done, ok, error = await _task(repo, handler, revert_task_id=sync_id)
    assert ok, error
    assert done.revert is not None
    assert done.revert.studio.rules_recorded is False
    assert done.revert.studio.films_restored == 4
    assert done.revert.studio.rules_deleted == [] and done.revert.studio.rules_restored == []
    assert any("规则没有恢复" in n for n in done.revert.notes)
    assert await _names(repo, FacetKind.STUDIO) == {"マックスエー": 3, "Max A": 1, "エスワン": 1}
    assert await _rules(repo, FacetKind.STUDIO) == rules_after_sync  # 规则一条没动
    assert [m.kind for m in await repo.list_reverts()] == [FacetKind.STUDIO]  # 标记照打


async def test_reverting_an_old_task_after_a_newer_sync_does_not_delete_rules_the_newer_sync_wrote(
    repo: Repository, tmp_path: Path, lineage: LineageStore
) -> None:
    """9896 这类旧任务之后又跑了新同步 (改过规则的目标): 撤回旧任务不会删掉、也不会改新同步写的规则; 预演里提示之后还有同步."""
    handler, _ = await _setup(repo, tmp_path)
    old_id, _r, ok, _e = await _task(repo, handler)
    assert ok
    async with repo._write_session() as session:
        for change in (await session.exec(select(FacetRuleChange))).all():
            await session.delete(change)
        await session.commit()
    conn = await lineage.connection()
    await conn.execute("UPDATE field_values SET task_id = NULL")
    await conn.commit()
    hot = HotSettings.model_validate({"facet_names": {"studio_order": ["manual", "ja"]}})
    newer_id, _r, ok, _e = await _task(repo, _handler(repo, FakeR18(MAKERS, LABELS), tmp_path, hot=hot))
    assert ok
    rules_now = await _rules(repo, FacetKind.STUDIO)
    assert rules_now["Max A"][0] == "マックスエー"  # 新同步改了目标

    _id, preview, ok, error = await _task(repo, handler, revert_task_id=old_id, dry_run=True)
    assert ok, error
    assert preview.revert is not None and preview.revert.studio.rules_deleted == []
    assert any(str(newer_id) in n and "之后还有" in n for n in preview.revert.notes)
    _id, _done, ok, error = await _task(repo, handler, revert_task_id=old_id)
    assert ok, error
    assert await _rules(repo, FacetKind.STUDIO) == rules_now


async def test_revert_refuses_what_it_cannot_undo(repo: Repository, tmp_path: Path, lineage: LineageStore) -> None:
    handler, _ = await _setup(repo, tmp_path)
    dry_id, _r, ok, _e = await _task(repo, handler, dry_run=True)
    assert ok
    for task_id, reason in ((9999, "没有任务"), (dry_id, "预演")):
        _id, _result, ok, error = await _task(repo, handler, revert_task_id=task_id, dry_run=True)
        assert not ok and error is not None and reason in error
    assert await _names(repo, FacetKind.STUDIO) == {"マックスエー": 3, "Max A": 1, "エスワン": 1}
    first_id, _r, ok, _e = await _task(repo, handler)
    revert_id, _r, ok, _e = await _task(repo, handler, revert_task_id=first_id)
    assert ok
    _id, _r, ok, error = await _task(repo, handler, revert_task_id=revert_id, dry_run=True)
    assert not ok and error is not None and "撤回" in error


async def test_revert_does_not_need_r18dev_and_does_not_touch_settings(
    repo: Repository, tmp_path: Path, lineage: LineageStore
) -> None:
    handler, _ = await _setup(repo, tmp_path)
    sync_id, _r, ok, _e = await _task(repo, handler)
    assert ok
    hot = HotSettings.model_validate({"facet_names": {"enabled": False}})
    offline = FacetNamesSyncHandler(repo, hot, r18_db=None, state_dir=tmp_path)
    _id, done, ok, error = await _task(repo, offline, revert_task_id=sync_id)
    assert ok, error
    assert done.revert is not None and done.revert.studio.films_restored == 4
    assert cast("HotSettings", hot).facet_names.enabled is False


async def test_clearing_a_marker_that_does_not_exist_reports_it(repo: Repository) -> None:
    assert await repo.clear_revert(12345) is False


async def test_revert_rules_puts_a_changed_rule_back_and_leaves_rules_changed_since_alone(repo: Repository) -> None:
    """规则前值 (真实的写规则路径): 改过的改回; 之后又被改过的不动."""
    evidence = {"source": "r18dev", "table": "derived_maker", "ids": [1], "imported_at": "t"}
    await repo.replace_auto_rules(FacetKind.STUDIO, {"x": ("A", evidence), "y": ("A", evidence)}, task_id=1)
    await repo.replace_auto_rules(FacetKind.STUDIO, {"x": ("B", evidence), "y": ("B", evidence)}, task_id=2)
    changes = await repo.list_rule_changes(FacetKind.STUDIO, 2)
    assert {(c.source_name, c.change, c.before_target, c.after_target) for c in changes if c.change != "run"} == {
        ("x", "changed", "A", "B"),
        ("y", "changed", "A", "B"),
    }
    await repo.replace_auto_rules(
        FacetKind.STUDIO, {"x": ("B", evidence), "y": ("C", evidence)}, task_id=3
    )  # y 之后又变了

    deleted, restored, recreated, untouched = await repo.revert_rules(
        FacetKind.STUDIO, changes
    )  # 含「run」记号行: 不当规则

    assert (deleted, restored, recreated, untouched) == ([], ["x"], [], ["y"])
    assert await _rules(repo, FacetKind.STUDIO) == {"x": ("A", "r18dev"), "y": ("C", "r18dev")}


async def test_locked_films_are_counted_apart_and_can_be_forced_back(
    repo: Repository, tmp_path: Path, lineage: LineageStore
) -> None:
    """(fork, A-18) 同步之后用户锁住片商的片: 撤回不改它, 单独计数, 记进「锁住未改」."""
    handler, _ = await _setup(repo, tmp_path)
    sync_id, _result, ok, _err = await _task(repo, handler)
    assert ok
    film = await repo.get_metadata_by_number("MAX-2")
    assert film is not None and film.id is not None
    await repo.set_metadata_locks(film.id, [MetadataField.STUDIO])

    _id, done, ok, error = await _task(repo, handler, revert_task_id=sync_id)

    assert ok, error
    assert done.revert is not None
    studio = done.revert.studio
    assert (studio.films_restored, studio.films_locked, studio.films_changed_since) == (3, 1, 0)
    assert [item.number for item in studio.locked_items] == ["MAX-2"]
    [(number, change)] = await repo.list_locked_pending(FacetKind.STUDIO)
    assert (number, change.before, change.after) == ("MAX-2", ["Max A"], ["マックスエー"])


async def test_failed_backup_leaves_no_locked_record(
    repo: Repository, tmp_path: Path, lineage: LineageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork, A-18) 撤回时备份失败: 什么都没改, 被锁挡下的记录也不留."""
    handler, _ = await _setup(repo, tmp_path)
    sync_id, _result, ok, _err = await _task(repo, handler)
    assert ok
    film = await repo.get_metadata_by_number("MAX-2")
    assert film is not None and film.id is not None
    await repo.set_metadata_locks(film.id, [MetadataField.STUDIO])

    async def broken() -> bool:
        return False

    monkeypatch.setattr(handler, "_backup", broken)
    _id, _done, ok, _error = await _task(repo, handler, revert_task_id=sync_id)

    assert not ok
    async with repo._session() as session:
        assert (await session.exec(select(FacetLockedSkip))).all() == []
