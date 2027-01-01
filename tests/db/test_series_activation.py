"""(fork) 系列门槛: 系列实体上的 ``activated_at`` 只升不降, 本库部数 >= 2 才激活; 激活时给这个系列下的影片排 NFO 过期检查."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlmodel import col, select

from amane.aggregate import tunables
from amane.config.manager import HotSettings
from amane.db.discard import DiscardRecord
from amane.db.models import Series, TaskStatus, TaskType

if TYPE_CHECKING:
    from amane.db.repository import Repository

_ACTIVE = (TaskStatus.QUEUED, TaskStatus.RUNNING)


async def _series(repo: Repository, name: str) -> Series:
    async with repo._session() as session:
        row = (await session.exec(select(Series).where(col(Series.name) == name))).first()
    assert row is not None
    return row


async def _stale_checks(repo: Repository) -> list[int]:
    tasks = await repo.find_tasks(task_types=[TaskType.OUTPUTS_STALE_CHECK], statuses=_ACTIVE)
    return sorted(int(t.payload["metadata_id"]) for t in tasks)


@pytest.mark.asyncio(loop_scope="function")
async def test_single_film_series_stays_inactive(repo: Repository) -> None:
    await repo.upsert_metadata(number="AAA-001", series="系列甲")
    assert (await _series(repo, "系列甲")).activated_at is None
    assert await _stale_checks(repo) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_second_film_activates_and_queues_stale_checks(repo: Repository) -> None:
    first = await repo.upsert_metadata(number="AAA-001", series="系列甲")
    await repo.upsert_metadata(number="AAA-002", series="系列甲")
    row = await _series(repo, "系列甲")
    assert row.activated_at is not None
    second = await repo.get_metadata_by_number("AAA-002")
    assert second is not None and first.id is not None and second.id is not None
    assert await _stale_checks(repo) == sorted([first.id, second.id])


@pytest.mark.asyncio(loop_scope="function")
async def test_activation_is_written_once(repo: Repository) -> None:
    await repo.upsert_metadata(number="AAA-001", series="系列甲")
    await repo.upsert_metadata(number="AAA-002", series="系列甲")
    stamp = (await _series(repo, "系列甲")).activated_at
    await repo.upsert_metadata(number="AAA-003", series="系列甲")
    assert (await _series(repo, "系列甲")).activated_at == stamp
    assert len(await _stale_checks(repo)) == 2  # 第三部不再触发: 只在从未激活变成激活时排一次


@pytest.mark.asyncio(loop_scope="function")
async def test_never_downgrades_after_discard(repo: Repository) -> None:
    await repo.upsert_metadata(number="AAA-001", series="系列甲")
    second = await repo.upsert_metadata(number="AAA-002", series="系列甲")
    assert second.id is not None
    await repo.apply_metadata_discard(second.id, DiscardRecord(), [])
    assert (await _series(repo, "系列甲")).activated_at is not None
    assert await repo.series_active("系列甲") is True


@pytest.mark.asyncio(loop_scope="function")
async def test_discarded_films_do_not_count(repo: Repository) -> None:
    first = await repo.upsert_metadata(number="AAA-001", series="系列甲")
    assert first.id is not None
    await repo.apply_metadata_discard(first.id, DiscardRecord(), [])
    await repo.upsert_metadata(number="AAA-002", series="系列甲")
    assert (await _series(repo, "系列甲")).activated_at is None
    assert await repo.series_active("系列甲") is False


@pytest.mark.asyncio(loop_scope="function")
async def test_undiscard_can_activate(repo: Repository) -> None:
    first = await repo.upsert_metadata(number="AAA-001", series="系列甲")
    assert first.id is not None
    await repo.apply_metadata_discard(first.id, DiscardRecord(), [])
    await repo.upsert_metadata(number="AAA-002", series="系列甲")
    await repo.clear_metadata_discard(first.id)
    assert (await _series(repo, "系列甲")).activated_at is not None
    assert len(await _stale_checks(repo)) == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_series_active_for_unknown_or_blank_name(repo: Repository) -> None:
    assert await repo.series_active("没有这个系列") is False
    assert await repo.series_active(None) is False
    assert await repo.series_active("  ") is False


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_activates_existing_without_queueing_per_film(repo: Repository) -> None:
    await repo.upsert_metadata(number="AAA-001", series="系列甲")
    await repo.upsert_metadata(number="BBB-001", series="系列乙")
    # 模拟升级前存量: 系列甲已有两部、却没有 activated_at
    async with repo._write_session() as session:
        from amane.db.models import Metadata

        session.add(Metadata(number="AAA-002", series="系列甲"))
        await session.commit()
    result = await repo.backfill_series_activation()
    assert result.newly_activated == 1 and result.total_activated == 1 and result.total_inactive == 1
    assert (await _series(repo, "系列甲")).activated_at is not None
    assert (await _series(repo, "系列乙")).activated_at is None
    again = await repo.backfill_series_activation()
    assert again.newly_activated == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_startup_backfill_queues_one_global_stale_check(repo: Repository) -> None:
    from amane.app.series_backfill import backfill_series_state
    from amane.db.models import Metadata

    await repo.upsert_metadata(number="AAA-001", series="系列甲")
    async with repo._write_session() as session:
        session.add(Metadata(number="AAA-002", series="系列甲"))
        await session.commit()
    result = await backfill_series_state(repo)
    assert result is not None and result.newly_activated == 1
    tasks = await repo.find_tasks(task_types=[TaskType.OUTPUTS_STALE_CHECK], statuses=_ACTIVE)
    assert [t.payload.get("metadata_id") for t in tasks] == [None]
    again = await backfill_series_state(repo)
    assert again is not None and again.newly_activated == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_facet_list_marks_inactive_series(repo: Repository) -> None:
    """分类页: 系列未激活 (本库 1 部) 的条目带 ``inactive``, 激活后没有; 别的分类恒为假."""
    from amane.db.models import FacetKind

    await repo.upsert_metadata(number="AAA-001", series="系列甲", studio="片商甲")
    await repo.upsert_metadata(number="BBB-001", series="系列乙")
    await repo.upsert_metadata(number="BBB-002", series="系列乙")
    items, _ = await repo.list_facets(FacetKind.SERIES)
    by_name = {i.name: i for i in items}
    assert by_name["系列甲"].inactive is True and by_name["系列甲"].count == 1
    assert by_name["系列乙"].inactive is False and by_name["系列乙"].count == 2
    single = await repo.get_facet(FacetKind.SERIES, by_name["系列甲"].id)
    assert single is not None and single.inactive is True
    studios, _ = await repo.list_facets(FacetKind.STUDIO)
    assert all(not s.inactive for s in studios)


async def _facet_id(repo: Repository, name: str) -> int:
    row = await _series(repo, name)
    assert row.id is not None
    return row.id


@pytest.mark.asyncio(loop_scope="function")
async def test_merging_two_single_film_series_activates_the_target(repo: Repository) -> None:
    """(整批审查 必须改 2) 两个各 1 部的系列合并成 2 部: 合并也要判激活, 不等下次启动补算."""
    from amane.db.models import FacetKind

    first = await repo.upsert_metadata(number="AAA-001", series="系列甲")
    second = await repo.upsert_metadata(number="AAA-002", series="系列乙")
    await repo.merge_facets(FacetKind.SERIES, await _facet_id(repo, "系列甲"), [await _facet_id(repo, "系列乙")])
    assert (await _series(repo, "系列甲")).activated_at is not None
    assert first.id is not None and second.id is not None
    assert await _stale_checks(repo) == sorted([first.id, second.id])


async def _activated_then_one_film_left(repo: Repository, name: str, prefix: str) -> None:
    """造一个激活过、现在名下只剩 1 部的系列 (第二部后来改到了别的系列)."""
    await repo.upsert_metadata(number=f"{prefix}-001", series=name)
    await repo.upsert_metadata(number=f"{prefix}-002", series=name)
    await repo.upsert_metadata(number=f"{prefix}-002", series="别的系列")
    for task in await repo.find_tasks(task_types=[TaskType.OUTPUTS_STALE_CHECK]):
        assert task.id is not None
        await repo.delete_task(task.id)


@pytest.mark.asyncio(loop_scope="function")
async def test_merge_carries_the_earliest_activation_into_the_target(repo: Repository) -> None:
    """激活过的系列并进没激活的: 激活只升不降, 目标继承 (较早的) 激活时间, 目标名下的片 NFO 要重看."""
    from amane.db.models import FacetKind

    await _activated_then_one_film_left(repo, "旧名", "AAA")
    stamp = (await _series(repo, "旧名")).activated_at
    assert stamp is not None
    async with repo._write_session() as session:
        session.add(Series(name="新名"))
        await session.commit()
    await repo.merge_facets(FacetKind.SERIES, await _facet_id(repo, "新名"), [await _facet_id(repo, "旧名")])
    assert (await _series(repo, "新名")).activated_at == stamp
    assert len(await _stale_checks(repo)) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_merge_keeps_the_target_activation_when_it_is_earlier(repo: Repository) -> None:
    from amane.db.models import FacetKind

    await repo.upsert_metadata(number="AAA-001", series="系列甲")
    await repo.upsert_metadata(number="AAA-002", series="系列甲")
    stamp = (await _series(repo, "系列甲")).activated_at
    await repo.upsert_metadata(number="BBB-001", series="系列乙")
    await repo.upsert_metadata(number="BBB-002", series="系列乙")
    before = len(await _stale_checks(repo))
    await repo.merge_facets(FacetKind.SERIES, await _facet_id(repo, "系列甲"), [await _facet_id(repo, "系列乙")])
    assert (await _series(repo, "系列甲")).activated_at == stamp
    assert len(await _stale_checks(repo)) == before  # 目标本来就激活着: 不是「从未激活变成激活」


@pytest.mark.asyncio(loop_scope="function")
async def test_rule_rewrite_of_a_series_name_carries_activation(repo: Repository) -> None:
    """治理规则把存量影片的系列名改写成另一个 (这里由标签改名带出的整片套规则触发): 新名继承激活状态."""
    from amane.db.models import FacetKind, FacetRule, FacetRuleAction

    await _activated_then_one_film_left(repo, "旧名", "AAA")
    stamp = (await _series(repo, "旧名")).activated_at
    await repo.upsert_metadata(number="AAA-001", series="旧名", tags=["标签甲"])
    async with repo._write_session() as session:
        session.add(
            FacetRule(kind=FacetKind.SERIES, source_name="旧名", action=FacetRuleAction.ALIAS, target_name="新名")
        )
        await session.commit()
    tags, _ = await repo.list_facets(FacetKind.TAG)
    await repo.rename_facet(FacetKind.TAG, tags[0].id, "标签乙")
    film = await repo.get_metadata_by_number("AAA-001")
    assert film is not None and film.series == "新名"
    assert (await _series(repo, "新名")).activated_at == stamp
    assert await _stale_checks(repo) == [film.id]


@pytest.mark.asyncio(loop_scope="function")
async def test_undoing_a_merge_gives_the_source_its_activation_back(repo: Repository) -> None:
    from amane.db.models import FacetDedupSource, FacetDedupStatus, FacetKind
    from amane.db.repo_types import FacetGroupDraft

    await _activated_then_one_film_left(repo, "旧名", "AAA")
    stamp = (await _series(repo, "旧名")).activated_at
    await repo.upsert_metadata(number="BBB-001", series="新名")
    draft = FacetGroupDraft(
        kind=FacetKind.SERIES,
        names=["旧名", "新名"],
        suggested_canonical="新名",
        reason="t",
        source=FacetDedupSource.RULE,
    )
    merged = await repo.merge_facet_group(
        FacetKind.SERIES, ["旧名", "新名"], "新名", review=(draft, FacetDedupStatus.AUTO_MERGED)
    )
    assert merged is not None and merged.review.id is not None
    await repo.undo_facet_group(merged.review.id)
    assert (await _series(repo, "旧名")).activated_at == stamp


@pytest.mark.asyncio(loop_scope="function")
async def test_series_threshold_follows_the_settings(repo: Repository) -> None:  # (fork, Q576 / G181)
    hot = HotSettings()
    hot.series_shelf.min_films = 3
    tunables.bind(lambda: hot)
    try:
        await repo.upsert_metadata(number="AAA-001", series="系列甲")
        await repo.upsert_metadata(number="AAA-002", series="系列甲")
        assert (await _series(repo, "系列甲")).activated_at is None
        await repo.upsert_metadata(number="AAA-003", series="系列甲")
        assert (await _series(repo, "系列甲")).activated_at is not None
    finally:
        tunables.bind(None)
