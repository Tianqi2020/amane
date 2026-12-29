"""(fork) 名字使用时间重叠的演员: 提待审, 不随演员刮削结案, 不重叠了撤下."""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from amane.config import HotSettings
from amane.db.models import ActorFieldReviewStatus
from amane.db.repos.actor_field_reviews import NAME_OVERLAP_FIELD, ActorIdentityDraft
from amane.db.repository import Repository
from amane.handlers.actor_name_overlap import record_name_overlap
from amane.handlers.actor_stage_name import StageNameUpdater
from amane.handlers.actor_work_index import work_index_problem
from amane.handlers.rule_targets import actor_targets
from amane.sources import runtime as sources_runtime
from amane.sources.pages import RawPageStore
from amane.sources.store import SourcesStore

OLD, NEW = "架空旧名", "架空新名"


async def _actor(repo: Repository, solo: dict[str, list[list[str]]]) -> int:
    created = await repo.get_actors_by_names([OLD])
    if created:
        actor = created[0]
    else:
        await repo.upsert_metadata("ZZZ-001", actors=[OLD])
        actor = (await repo.get_actors_by_names([OLD]))[0]
    actor.raw = {"avbase": {"name": OLD, "solo_credits": solo}, "minnano": {"name": OLD, "aliases": [NEW]}}
    await repo.save_actor(actor)
    assert actor.id is not None
    await repo.replace_actor_identity_records(
        actor.id, [ActorIdentityDraft(site, "films", "accepted", 1, 1, "", {}, None) for site in ("avbase", "minnano")]
    )
    return actor.id


@pytest.mark.asyncio
async def test_overlap_review_is_written_kept_and_closed(repo: Repository) -> None:
    both = {
        OLD: [["2024-01-01", "ZZA-001"], ["2024-09-01", "ZZA-003"]],
        NEW: [["2024-05-01", "ZZA-002"], ["2024-06-01", "ZZA-004"]],
    }
    actor_id = await _actor(repo, both)

    await record_name_overlap(repo, actor_id, None)
    await repo.replace_actor_field_reviews(actor_id, [])

    [row] = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert row.field == NAME_OVERLAP_FIELD and row.status is ActorFieldReviewStatus.PENDING
    assert OLD in row.reason and NEW in row.reason and "ZZA-002" in row.reason

    await repo.resolve_actor_field_review(row.id or 0)
    await record_name_overlap(repo, actor_id, None)
    [row] = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert row.status is ActorFieldReviewStatus.RESOLVED

    await _actor(repo, {OLD: [["2022-01-01", "ZZA-001"]], NEW: [["2024-05-01", "ZZA-002"]]})
    await record_name_overlap(repo, actor_id, None)
    assert not await repo.list_actor_field_reviews(status=ActorFieldReviewStatus.PENDING)


@pytest.mark.asyncio
async def test_an_overlap_made_by_one_lone_work_is_not_reviewed(repo: Repository) -> None:
    lone = {OLD: [["2024-01-01", "ZZA-001"], ["2024-09-01", "ZZA-003"]], NEW: [["2024-05-01", "ZZA-002"]]}
    actor_id = await _actor(repo, lone)

    await record_name_overlap(repo, actor_id, None)

    assert not await repo.list_actor_field_reviews(actor_id=actor_id)


@pytest.mark.asyncio
async def test_rule_targets_read_the_sougouwiki_page(repo: Repository) -> None:
    both = {
        OLD: [["2024-01-01", "ZZA-001"], ["2024-09-01", "ZZA-003"]],
        NEW: [["2024-05-01", "ZZA-002"], ["2024-06-01", "ZZA-004"]],
    }
    actor_id = await _actor(repo, both)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.raw = {"avbase": {"name": OLD, "solo_credits": both}, "sougouwiki": {"name": OLD, "aliases": [NEW]}}
    await repo.save_actor(actor)
    await repo.replace_actor_identity_records(
        actor_id,
        [ActorIdentityDraft(site, "films", "accepted", 1, 1, "", {}, None) for site in ("avbase", "sougouwiki")],
    )

    assert await actor_targets(["actor-name-usage"], repo, [actor_id]) == [actor_id]


BOTH = {
    OLD: [["2024-01-01", "ZZA-001"], ["2024-09-01", "ZZA-003"]],
    NEW: [["2024-05-01", "ZZA-002"], ["2024-06-01", "ZZA-004"]],
}


@pytest.mark.work_index_guard
@pytest.mark.asyncio
async def test_without_a_source_store_no_review_is_added_or_closed(repo: Repository) -> None:
    actor_id = await _actor(repo, BOTH)
    with capture_logs() as logs:
        await record_name_overlap(repo, actor_id, None)
    assert not await repo.list_actor_field_reviews(actor_id=actor_id)
    [warned] = [e for e in logs if e["log_level"] == "warning"]
    assert "set_store" in warned["reason"] and warned["actor_id"] == actor_id


@pytest.mark.work_index_guard
@pytest.mark.asyncio
@pytest.mark.parametrize("rule", ["actor-name-usage", "actor-name-doubt"])
async def test_rule_targets_are_not_picked_without_a_source_store(repo: Repository, rule: str) -> None:
    actor_id = await _actor(repo, BOTH)
    with pytest.raises(RuntimeError, match="来源库未就绪"):  # 抛出 = 登记不记完成, 下次再挑
        await actor_targets([rule], repo, [actor_id])


@pytest.mark.work_index_guard
@pytest.mark.asyncio
async def test_a_working_source_store_changes_nothing(repo: Repository, tmp_path: Path) -> None:
    actor_id = await _actor(repo, BOTH)
    async with _source_store(tmp_path):
        assert await work_index_problem() is None
        await record_name_overlap(repo, actor_id, None)
    [row] = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert row.field == NAME_OVERLAP_FIELD


@pytest.mark.work_index_guard
@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["sources.db", "raw-pages.db"])
async def test_an_unopenable_database_keeps_the_review_and_the_name(
    repo: Repository, tmp_path: Path, broken: str
) -> None:
    actor_id = await _actor(repo, BOTH)
    (tmp_path / broken).write_bytes(b"not a database " * 100)
    async with _source_store(tmp_path):
        assert broken in (await work_index_problem() or "")
        await record_name_overlap(repo, actor_id, None)
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        assert await StageNameUpdater(repo, HotSettings()).latest_name(actor, None) is None
    assert not await repo.list_actor_field_reviews(actor_id=actor_id)


@contextlib.asynccontextmanager
async def _source_store(folder: Path) -> AsyncIterator[None]:
    pages = RawPageStore(folder / "raw-pages.db")
    store = SourcesStore(folder / "sources.db", pages)
    previous = sources_runtime.get_store()
    sources_runtime.set_store(store)
    try:
        yield
    finally:
        sources_runtime.set_store(previous)
        await store.close()
        await pages.close()


@pytest.mark.asyncio
async def test_a_name_held_back_gets_a_review(repo: Repository, tmp_path: Path) -> None:
    similar = "架空旧子"  # 与 OLD 开头两个字相同
    solo = {OLD: [["2024-01-01", "ZZA-001"]], similar: [["2026-01-01", "ZZA-002"], ["2026-02-01", "ZZA-003"]]}
    actor_id = await _actor(repo, solo)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.raw = {"avbase": {"name": OLD, "solo_credits": solo}, "minnano": {"name": OLD, "aliases": [similar]}}
    await repo.save_actor(actor)

    await record_name_overlap(repo, actor_id, None)

    [row] = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert row.field == NAME_OVERLAP_FIELD and row.status is ActorFieldReviewStatus.PENDING
    assert "写法相近" in row.reason and similar in row.reason
    assert "ZZA-003" in row.reason and "ZZA-001" in row.reason
    assert await actor_targets(["actor-name-doubt"], repo, [actor_id]) == [actor_id]

    await repo.resolve_actor_field_review(row.id or 0)
    await record_name_overlap(repo, actor_id, None)
    [row] = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert row.status is ActorFieldReviewStatus.RESOLVED


@pytest.mark.work_index_guard
@pytest.mark.asyncio
async def test_a_locked_source_query_keeps_the_review_and_the_name(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    actor_id = await _actor(repo, BOTH)
    async with _source_store(tmp_path):
        store = sources_runtime.get_store()
        assert store is not None
        conn = await store.connection()

        def locked(*_: object, **__: object) -> None:
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(conn, "execute", locked)
        assert "sources.db" in (await work_index_problem() or "")
        await record_name_overlap(repo, actor_id, None)
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        assert await StageNameUpdater(repo, HotSettings()).latest_name(actor, None) is None
        monkeypatch.undo()
    assert not await repo.list_actor_field_reviews(actor_id=actor_id)
