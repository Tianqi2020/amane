"""(fork) 系列门槛: 系列实体上的 ``activated_at`` 只升不降, 本库部数 >= 2 才激活; 激活时给这个系列下的影片排 NFO 过期检查."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlmodel import col, select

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
