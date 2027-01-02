"""(fork, Q336) 非刮削路径 (``flush_scope``): 改名 / 拆分 / 别名改挂 / 补挂 / 手改 / 删与合并各记一行, 带引用与操作人."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
from sqlmodel import col, select, update

from amane import operator_context
from amane.db.models import Actor, FacetKind, Metadata, MetadataActor
from amane.db.repo_types import WriteMode
from amane.db.repos.alias_reassign import AliasPlan
from amane.enums import TaskType
from amane.handlers.models import ScrapePayload
from amane.lineage import cast_changes as cc
from amane.lineage import runtime
from amane.lineage.cast_changes import CastChange, ChangeKind, Reason, TriggerKind
from amane.lineage.guard import lineage_write
from amane.lineage.store import LineageStore
from amane.lineage.trace import selfcheck
from amane.lineage.trigger import trigger_for_task
from tests.db.test_actor_split import _seed

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncGenerator[LineageStore]:
    s = LineageStore(tmp_path / "lineage.db")
    runtime.set_store(s)
    yield s
    runtime.set_store(None)
    await s.close()


async def _film(repo: Repository, number: str, *actors: str) -> tuple[int, dict[str, int]]:
    """直接建行 (不在写库范围里, 不留记录), 按名字建演员并挂上."""
    ids: dict[str, int] = {}
    async with repo._write_session() as session:
        film = Metadata(number=number, actors=list(actors))
        session.add(film)
        await session.flush()
        assert film.id is not None
        for position, name in enumerate(actors):
            actor = (await session.exec(select(Actor).where(col(Actor.name) == name))).first()
            if actor is None:
                actor = Actor(name=name)
                session.add(actor)
                await session.flush()
            assert actor.id is not None
            ids[name] = actor.id
            session.add(MetadataActor(metadata_id=film.id, actor_id=actor.id, position=position))
        await session.commit()
    return film.id, ids


async def _rows(store: LineageStore, metadata_id: int) -> list[CastChange]:
    return [r.change for r in await cc.list_for_movie(await store.connection(), metadata_id)]


async def test_facet_rename_is_renamed_with_operator_and_approval(repo: Repository, store: LineageStore) -> None:
    film, ids = await _film(repo, "A-1", "旧名", "别人")
    with operator_context.as_operator("api:tester", "用户同意改名"):
        await repo.rename_facet(FacetKind.ACTOR, ids["旧名"], "新名")
    [change] = await _rows(store, film)
    assert (change.change, change.person, change.person_before) == (ChangeKind.RENAMED, "新名", "旧名")
    assert (change.actor_id, change.actor_id_before, change.person_key) == (
        ids["旧名"],
        ids["旧名"],
        f"actor:{ids['旧名']}",
    )
    # 演员页按 actor_id 查得到
    assert [r.change.person for r in await cc.list_for_actor(await store.connection(), ids["旧名"])] == ["新名"]
    assert change.reason is Reason.ACTOR_RENAME and change.reason_text == "演员改展示名：旧名 → 新名"
    trigger = change.triggered_by
    assert trigger is not None and trigger.kind is TriggerKind.ACTOR_RENAME
    assert (trigger.operator, trigger.approval) == ("api:tester", "用户同意改名")
    assert trigger.refs["old_name"] == "旧名" and trigger.refs["new_name"] == "新名"


async def test_actor_delete_is_not_a_rename(repo: Repository, store: LineageStore) -> None:
    film, ids = await _film(repo, "A-1", "甲", "乙")
    await repo.batch_delete_facets(FacetKind.ACTOR, [ids["乙"]])
    [change] = await _rows(store, film)
    assert (change.change, change.person, change.reason) == (ChangeKind.REMOVED, "乙", Reason.FACET_DELETE)
    assert change.actor_id == ids["乙"]
    assert change.triggered_by is not None and change.triggered_by.kind is TriggerKind.MANUAL


async def test_merge_renames_or_drops_the_duplicate(repo: Repository, store: LineageStore) -> None:
    only, ids = await _film(repo, "A-1", "源")
    both, more = await _film(repo, "A-2", "目标", "源")
    await repo.merge_facets(FacetKind.ACTOR, more["目标"], [ids["源"]])
    [renamed] = await _rows(store, only)
    assert (renamed.change, renamed.person_before, renamed.reason) == (ChangeKind.RELINKED, "源", Reason.ACTOR_RENAME)
    assert (renamed.actor_id_before, renamed.actor_id) == (ids["源"], more["目标"])
    [dropped] = await _rows(store, both)
    assert (dropped.change, dropped.person, dropped.reason) == (ChangeKind.REMOVED, "源", Reason.MERGED_DUPLICATE)
    assert dropped.actor_id == ids["源"]


async def test_split_and_revert_carry_correction_refs(repo: Repository, store: LineageStore) -> None:
    actor_id, films = await _seed(repo)
    new_id = await repo.split_actor(actor_id, await repo.plan_actor_split(actor_id), batch_id="b1")
    assert new_id is not None
    [change] = await _rows(store, films[2])
    assert change.change is ChangeKind.RELINKED and change.reason is Reason.ACTOR_SPLIT
    assert (change.actor_id_before, change.actor_id) == (actor_id, new_id)
    assert change.triggered_by is not None
    refs = change.triggered_by.refs
    assert refs["new_actor_id"] == new_id and refs["actor_correction_id"] and refs["split_plan"]["move_id"]
    await repo.revert_actor_corrections(batch_id="b1")
    reverted = (await _rows(store, films[2]))[-1]
    assert reverted.reason is Reason.ACTOR_SPLIT and reverted.person == "MIMI"
    assert (reverted.actor_id_before, reverted.actor_id) == (new_id, actor_id)


async def test_alias_reassign(repo: Repository, store: LineageStore) -> None:
    film, ids = await _film(repo, "A-1", "保留者")
    plan = AliasPlan(ids["保留者"], "保留者", "别名者", {film: "理由"}, numbers={film: "A-1"})
    done = await repo.apply_alias_reassign(plan, batch_id="b2")
    assert done is not None
    [change] = await _rows(store, film)
    assert (change.change, change.person, change.person_before) == (ChangeKind.RELINKED, "别名者", "保留者")
    assert (change.actor_id_before, change.actor_id) == (ids["保留者"], done[0])
    assert change.reason is Reason.ALIAS_REASSIGN and change.triggered_by is not None
    assert change.triggered_by.refs["new_actor_id"] == done[0] and change.triggered_by.refs["actor_correction_id"]


async def test_relink_after_alias_is_added(repo: Repository, store: LineageStore) -> None:
    await repo.upsert_metadata(
        "R-1",
        actors=["甲", "旧名"],
        raw={
            "javdb": {"actors": [{"name": "甲", "gender": "female"}]},
            "local_nfo": {"actors": [{"name": n, "gender": "female"} for n in ("甲", "旧名")]},
        },
    )
    await repo.upsert_metadata("R-2", actors=["新名"])
    meta = await repo.get_metadata_by_number("R-1")
    assert meta is not None and meta.id is not None
    [owner] = await repo.get_actors_by_names(["新名"])
    assert owner.id is not None and await repo.add_actor_alias(owner.id, "旧名")
    change = (await _rows(store, meta.id))[-1]
    assert (change.change, change.person, change.person_before) == (ChangeKind.RENAMED, "新名", "旧名")
    assert change.reason is Reason.RELINK and change.triggered_by is not None
    assert change.triggered_by.kind is TriggerKind.RELINK
    assert change.actor_id == owner.id


async def test_link_only_relink_is_recorded(repo: Repository, store: LineageStore) -> None:
    """名单写法没变, 只是补挂上了演员."""
    async with repo._write_session() as session:  # 名单里有「乙」, 关联行只挂了「甲」
        meta = Metadata(number="A-1", actors=["甲", "乙"])
        first = Actor(name="甲")
        session.add(meta)
        session.add(first)
        await session.flush()
        assert meta.id is not None and first.id is not None
        film = meta.id
        session.add(MetadataActor(metadata_id=film, actor_id=first.id, position=0))
        other = Actor(name="乙")
        session.add(other)
        await session.flush()
        other_id = other.id
        await session.commit()  # 建出「乙」后提交钩子自动补挂
    [change] = await _rows(store, film)
    assert (change.change, change.person, change.person_before) == (ChangeKind.RELINKED, "乙", "乙")
    assert (change.actor_id_before, change.actor_id, change.reason) == (None, other_id, Reason.RELINK)
    assert change.anchor.startswith("relink@")


async def test_after_commit_relink_inside_a_scrape_scope_is_recorded(repo: Repository, store: LineageStore) -> None:
    """刮削范围里建出演员, 提交钩子给别的片补挂: 那些片各有自己的记录."""
    await repo.upsert_metadata(
        "B-2",
        actors=["丙", "旧名"],
        raw={
            "javdb": {"actors": [{"name": "丙", "gender": "female"}]},
            "local_nfo": {"actors": [{"name": n, "gender": "female"} for n in ("丙", "旧名")]},
        },
    )
    async with repo._write_session() as session:  # 「甲」还没有实体
        film = Metadata(number="B-1", actors=["甲"])
        session.add(film)
        await session.commit()
        first = film.id
    second = await repo.get_metadata_by_number("B-2")
    assert first is not None and second is not None and second.id is not None

    async with lineage_write("scrape", manual_record=True):
        await repo.upsert_metadata("N-1", actors=["甲"])
        await repo.upsert_metadata("N-2", actors=["新名"])
        [owner] = await repo.get_actors_by_names(["新名"])
        assert owner.id is not None and await repo.add_actor_alias(owner.id, "旧名")

    [linked] = await _rows(store, first)  # 名单没变, 只挂上了连接
    assert (linked.change, linked.person, linked.reason) == (ChangeKind.RELINKED, "甲", Reason.RELINK)
    assert linked.actor_id is not None and linked.source == "actor_relink"
    renamed = (await _rows(store, second.id))[-1]  # 别名换成展示名
    assert (renamed.person, renamed.person_before, renamed.reason) == ("新名", "旧名", Reason.RELINK)
    conn = await store.connection()
    cursor = await conn.execute(
        "SELECT value, source FROM field_values WHERE number = 'B-2' AND field = 'actors' AND superseded_by IS NULL"
    )
    values = [tuple(row) for row in await cursor.fetchall()]  # 一人一行
    assert ('"新名"', "actor_relink") in values and ('"旧名"', "upsert") not in values


async def test_upsert_without_actors_records_nothing(repo: Repository, store: LineageStore) -> None:
    """查重审核「分别录入」新建的空条目: 没有演员, 不产生演员表改动."""
    meta = await repo.upsert_metadata("D-1", variant="2020")
    assert meta.id is not None and await _rows(store, meta.id) == []
    assert not await cc.count_by_reason(await store.connection())


async def test_bulk_actor_statement_shows_up_in_selfcheck(repo: Repository, store: LineageStore) -> None:
    await _film(repo, "A-1", "甲")
    async with lineage_write("write_fields"), repo._write_session() as session:
        await session.exec(update(Metadata).values(actors=["乙"]))
        await session.commit()
    kinds = {issue.kind for issue in await selfcheck(store, [])}
    assert "cast_bulk_unrecorded" in kinds


async def test_manual_edit(repo: Repository, store: LineageStore) -> None:
    film, _ids = await _film(repo, "A-1", "甲")
    with operator_context.as_operator("ui"):
        await repo.update_metadata(film, mode=WriteMode.MANUAL, actors=["甲", "乙"])
    [change] = await _rows(store, film)
    assert (change.change, change.person, change.reason) == (ChangeKind.ADDED, "乙", Reason.MANUAL)
    [added] = await repo.get_actors_by_names(["乙"])
    assert change.actor_id == added.id
    assert change.triggered_by is not None and change.triggered_by.operator == "ui"
    assert change.source == "update_metadata" and change.anchor.startswith("fv:")


async def test_standalone_upsert_is_unexplained(repo: Repository, store: LineageStore) -> None:
    meta = await repo.upsert_metadata("U-1", actors=["甲"])
    assert meta.id is not None
    [change] = await _rows(store, meta.id)
    assert (change.reason, change.signal) == (Reason.UNEXPLAINED, "origin:upsert")


async def test_trigger_for_task_reads_the_task_and_its_run(repo: Repository, store: LineageStore) -> None:
    conn = await store.connection()
    await conn.execute(
        "INSERT INTO recompute_runs (run_id, scope, params, state, created_at, code_version, source) "
        "VALUES ('r1', 'all', '{\"rule_change_ids\": [\"PR1\"]}', 'done', 't', 'v', 's')"
    )
    await conn.commit()
    task = await repo.create_task(TaskType.SCRAPE, ScrapePayload(number="A-1", offline=True).model_dump(mode="json"))
    assert task.id is not None
    with operator_context.as_task(task.id):
        trigger = await trigger_for_task(repo, store, task.id, adopt_run_id="r1")
    assert (trigger.kind, trigger.run_id, trigger.rule_change_ids) == (TriggerKind.RULE_RERUN, "r1", ("PR1",))
    assert trigger.task_type == "scrape" and trigger.operator == f"task:{task.id}"
    plain = await trigger_for_task(repo, store, 999999)
    assert (plain.kind, plain.task_id, plain.run_id) == (TriggerKind.SCRAPE, 999999, None)
    # (Q337) 排着时并进来的来源也算: 先排的是共演采纳 (没有运行编号), 规则重算后来并进来
    payload = ScrapePayload(number="A-1", offline=True, adopt_also=["r1"]).model_dump(mode="json")
    merged = await repo.create_task(TaskType.SCRAPE, payload)
    trigger = await trigger_for_task(repo, store, merged.id)
    assert (trigger.kind, trigger.rule_change_ids) == (TriggerKind.RULE_RERUN, ("PR1",))
    assert trigger.refs == {"adopt_also": ["r1"]}


async def _restore_latest(repo: Repository) -> None:
    records, _ = await repo.list_undo_records()
    assert records[0].id is not None
    result = await repo.restore_undo(records[0].id)
    assert result is not None and result.restored


async def test_undo_of_a_rename_is_recorded(repo: Repository, store: LineageStore) -> None:
    film, ids = await _film(repo, "A-1", "旧名", "别人")
    await repo.rename_facet(FacetKind.ACTOR, ids["旧名"], "新名")
    with operator_context.as_operator("api:tester", None):
        await _restore_latest(repo)
    _renamed, back = await _rows(store, film)
    assert (back.change, back.person, back.person_before) == (ChangeKind.RENAMED, "旧名", "新名")
    assert (back.actor_id_before, back.actor_id, back.reason) == (ids["旧名"], ids["旧名"], Reason.MANUAL)
    trigger = back.triggered_by
    assert trigger is not None and trigger.kind is TriggerKind.MANUAL and trigger.operator == "api:tester"
    assert trigger.refs["origin"] == "undo_restore" and trigger.refs["undo_record_id"]
    current = await store.rows("field_values", {"number": "A-1", "field": "actors", "superseded_by": None})
    assert {(r["value"], r["source"]) for r in current} == {('"旧名"', "undo_restore"), ('"别人"', "undo_restore")}


async def test_undo_of_an_actor_delete_records_her_coming_back(repo: Repository, store: LineageStore) -> None:
    film, ids = await _film(repo, "A-1", "甲", "乙")
    await repo.batch_delete_facets(FacetKind.ACTOR, [ids["乙"]])
    await _restore_latest(repo)
    _removed, back = await _rows(store, film)
    assert (back.change, back.person, back.reason) == (ChangeKind.ADDED, "乙", Reason.MANUAL)
    assert back.actor_id == ids["乙"]


async def test_undo_of_an_actor_merge_is_recorded(repo: Repository, store: LineageStore) -> None:
    """合并记录的放回走查重合并的撤销 (仓库函数), 不经 ``undo/restore.py`` 的逐行改回."""
    film, ids = await _film(repo, "A-1", "源")
    _other, more = await _film(repo, "A-2", "目标")
    await repo.merge_facets(FacetKind.ACTOR, more["目标"], [ids["源"]])
    await _restore_latest_any(repo)
    back = (await _rows(store, film))[-1]
    assert (back.person, back.person_before) == ("源", "目标")


async def _restore_latest_any(repo: Repository) -> None:
    records, _ = await repo.list_undo_records()
    assert records[0].id is not None
    assert await repo.restore_undo(records[0].id) is not None
