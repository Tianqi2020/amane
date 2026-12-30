"""(fork, Q336) 非刮削路径 (``flush_scope``): 改名 / 拆分 / 别名改挂 / 补挂 / 手改 / 删与合并各记一行, 带引用与操作人."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
from sqlmodel import col, select

from amane import operator_context
from amane.db.models import Actor, FacetKind, Metadata, MetadataActor
from amane.db.repo_types import WriteMode
from amane.db.repos.alias_reassign import AliasPlan
from amane.enums import TaskType
from amane.handlers.models import ScrapePayload
from amane.lineage import cast_changes as cc
from amane.lineage import runtime
from amane.lineage.cast_changes import CastChange, ChangeKind, Reason, TriggerKind
from amane.lineage.store import LineageStore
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
    assert change.triggered_by is not None and change.triggered_by.kind is TriggerKind.MANUAL


async def test_merge_renames_or_drops_the_duplicate(repo: Repository, store: LineageStore) -> None:
    only, ids = await _film(repo, "A-1", "源")
    both, more = await _film(repo, "A-2", "目标", "源")
    await repo.merge_facets(FacetKind.ACTOR, more["目标"], [ids["源"]])
    [renamed] = await _rows(store, only)
    assert (renamed.change, renamed.person_before, renamed.reason) == (ChangeKind.RENAMED, "源", Reason.ACTOR_RENAME)
    [dropped] = await _rows(store, both)
    assert (dropped.change, dropped.person, dropped.reason) == (ChangeKind.REMOVED, "源", Reason.MERGED_DUPLICATE)


async def test_split_and_revert_carry_correction_refs(repo: Repository, store: LineageStore) -> None:
    actor_id, films = await _seed(repo)
    new_id = await repo.split_actor(actor_id, await repo.plan_actor_split(actor_id), batch_id="b1")
    assert new_id is not None
    [change] = await _rows(store, films[2])
    assert change.change is ChangeKind.RENAMED and change.reason is Reason.ACTOR_SPLIT
    assert change.triggered_by is not None
    refs = change.triggered_by.refs
    assert refs["new_actor_id"] == new_id and refs["actor_correction_id"] and refs["split_plan"]["move_id"]
    await repo.revert_actor_corrections(batch_id="b1")
    reverted = (await _rows(store, films[2]))[-1]
    assert reverted.reason is Reason.ACTOR_SPLIT and reverted.person == "MIMI"


async def test_alias_reassign(repo: Repository, store: LineageStore) -> None:
    film, ids = await _film(repo, "A-1", "保留者")
    plan = AliasPlan(ids["保留者"], "保留者", "别名者", {film: "理由"}, numbers={film: "A-1"})
    done = await repo.apply_alias_reassign(plan, batch_id="b2")
    assert done is not None
    [change] = await _rows(store, film)
    assert (change.change, change.person, change.person_before) == (ChangeKind.RENAMED, "别名者", "保留者")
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


async def test_manual_edit(repo: Repository, store: LineageStore) -> None:
    film, _ids = await _film(repo, "A-1", "甲")
    with operator_context.as_operator("ui"):
        await repo.update_metadata(film, mode=WriteMode.MANUAL, actors=["甲", "乙"])
    [change] = await _rows(store, film)
    assert (change.change, change.person, change.reason) == (ChangeKind.ADDED, "乙", Reason.MANUAL)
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
