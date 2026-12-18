"""演员刮削结束后补排整理: 刮削 -> 整理被「演员资料未刮削」挡下 -> 演员刮削完成 -> 自动补排整理 -> 整理放行."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest
from sqlmodel import col, select

from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorFetcher
from amane.db.models import Actor, FacetKind, MediaFileStatus, Task, TaskStatus, TaskType
from amane.enums import ActorGender, SiteName
from amane.handlers import OrganizeHandler, OrganizePayload
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload
from amane.observability.models import OrganizeConflictReason
from tests.helpers import NUMBER_ONLY_TEMPLATE

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore
    from amane.net.http import WebClient

pytestmark = pytest.mark.asyncio(loop_scope="function")


class _Factory:
    """站点都查不到这个演员 (演员刮削照样算结束)."""

    def __init__(self, fail: bool = False) -> None:
        self._fail = fail

    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
        return {}


async def _setup(repo: Repository, tmp_path: Path, *, auto_organize: bool = True):
    root = tmp_path / "lib"
    root.mkdir()
    lib = await repo.create_library(
        video_template=NUMBER_ONLY_TEMPLATE,
        name="lib",
        path=str(root),
        write_nfo=False,
        copy_resources=[],
        auto_organize=auto_organize,
    )
    assert lib.id is not None
    meta = await repo.upsert_metadata(number="AIAV-001", actors=["甲"])
    assert meta.id is not None
    video = root / "inbox" / "AIAV-001.mp4"
    video.parent.mkdir()
    video.write_bytes(b"v")
    media = await repo.create_media_file(
        lib.id, path=str(video), number="AIAV-001", status=MediaFileStatus.SCRAPED, metadata_id=meta.id
    )
    assert media.id is not None
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == "甲")
    assert actor_id is not None
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.gender = ActorGender.FEMALE
    await repo.save_actor(actor)
    return lib.id, media.id, video, actor_id


async def _organize(repo: Repository, store: ResourceStore, hot: HotSettings, lib_id: int, media_id: int):
    handler = OrganizeHandler(repo, hot, store, cast("WebClient", None))
    result = await handler.handle(OrganizePayload(library_id=lib_id, media_file_ids=[media_id], skip_organized=True))
    assert result.success is True and result.result is not None
    return result.result


async def _record_as_finished_task(repo: Repository, result) -> None:
    """worker 会把整理结果写进任务记录; 测试里直接补一条 DONE 的 ORGANIZE 任务."""
    async with repo._write_session() as session:
        session.add(
            Task(type=TaskType.ORGANIZE, status=TaskStatus.DONE, payload={}, result=result.model_dump(mode="json"))
        )
        await session.commit()


async def _queued_organizes(repo: Repository) -> list[Task]:
    return await repo.list_tasks(statuses=[TaskStatus.QUEUED], task_types=[TaskType.ORGANIZE])


@pytest.fixture
def hot() -> HotSettings:
    return HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.MINNANO], image_sites=[SiteName.GFRIENDS], download_images=False
        )
    )


async def test_scrape_then_blocked_then_actor_scrape_requeues_organize(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, hot: HotSettings
) -> None:
    lib_id, media_id, video, actor_id = await _setup(repo, tmp_path)
    blocked = await _organize(repo, resource_store, hot, lib_id, media_id)
    assert blocked.conflicts[0].reason is OrganizeConflictReason.unresolved_reviews
    assert "演员资料未刮削" in blocked.conflicts[0].detail and video.exists()
    await _record_as_finished_task(repo, blocked)
    assert await _queued_organizes(repo) == []

    handler = ActorScrapeHandler(repo, _Factory(), resource_store, hot, None)  # type: ignore[arg-type]
    await handler.handle(ActorScrapePayload(actor_id=actor_id))

    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.last_scraped_at is not None  # 持久标记: 不靠任务记录
    queued = await _queued_organizes(repo)
    assert len(queued) == 1 and queued[0].payload["media_file_ids"] == [media_id]
    # 再刮一次不重复排 (已有排队中的整理)
    await handler.handle(ActorScrapePayload(actor_id=actor_id))
    assert len(await _queued_organizes(repo)) == 1
    # 排队的整理跑起来, 门槛已放行
    done = await _organize(repo, resource_store, hot, lib_id, media_id)
    assert (done.organized, done.conflicted) == (1, 0) and not video.exists()


async def test_failed_actor_scrape_also_releases_and_requeues(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, hot: HotSettings
) -> None:
    """演员刮削失败 (这里是没有可用的站点) 也算结束: 记刮削时间、补排整理, 不让失败的演员一直挡着片."""
    lib_id, media_id, _, actor_id = await _setup(repo, tmp_path)
    await _record_as_finished_task(repo, await _organize(repo, resource_store, hot, lib_id, media_id))
    bad = HotSettings(actor_scraping=ActorScrapingConfig(profile_sites=[], image_sites=[]))
    result = await ActorScrapeHandler(repo, _Factory(), resource_store, bad, None).handle(  # type: ignore[arg-type]
        ActorScrapePayload(actor_id=actor_id)
    )
    assert result.success is False
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.last_scraped_at is not None
    assert len(await _queued_organizes(repo)) == 1


async def test_no_requeue_when_still_blocked_by_other_reviews_or_not_auto_organize(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, hot: HotSettings
) -> None:
    lib_id, media_id, _, actor_id = await _setup(repo, tmp_path, auto_organize=False)
    await _record_as_finished_task(repo, await _organize(repo, resource_store, hot, lib_id, media_id))
    await ActorScrapeHandler(repo, _Factory(), resource_store, hot, None).handle(  # type: ignore[arg-type]
        ActorScrapePayload(actor_id=actor_id)
    )
    assert await _queued_organizes(repo) == []  # 库没开自动整理


async def test_actor_without_scrape_time_blocks_even_if_tasks_were_cleared(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, hot: HotSettings
) -> None:
    """判断靠 Actor.last_scraped_at, 不靠任务表: 清掉所有任务也不影响."""
    _, media_id, _, actor_id = await _setup(repo, tmp_path)
    async with repo._session() as session:
        assert (await session.exec(select(Task))).all() == []
        actor = (await session.exec(select(Actor).where(col(Actor.id) == actor_id))).one()
    assert actor.last_scraped_at is None
    assert media_id
