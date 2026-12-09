"""新演员的 ACTOR_SCRAPE 入队: 与影片刮削后继 (``ScrapeHandler._actor_scrape_followups``) 共用同一套开关与条件.

``Repository`` 的写事务新建演员 (审核重试、手动改演员、其它任何经 ``resolve_actor_by_name`` 的入口) 时,
事务提交后据此排上演员刮削; 刮削路径自己的 ``upsert_metadata`` 不走这里, 由刮削任务的后继统一排.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from ..enums import TaskType
from .actor_stage_name import is_actor_scraped
from .models import ActorScrapePayload

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from ..config import HotSettings
    from ..db.models import Actor
    from ..db.repository import Repository

logger = structlog.get_logger()

#: 批量产生的演员任务不能抢占影片任务 (与刮削后继一致).
ACTOR_FOLLOWUP_PRIORITY = -1


def actors_needing_scrape(hot: HotSettings, actors: Iterable[Actor]) -> list[int]:
    """``actor_scraping.auto_scrape`` 开着时, 返回还没有站点快照的演员 id; 关着返回空."""
    if not hot.actor_scraping.auto_scrape:
        return []
    return [a.id for a in actors if a.id is not None and not is_actor_scraped(a.raw)]


async def enqueue_new_actor_scrapes(repo: Repository, hot: HotSettings, actor_ids: list[int]) -> int:
    """为刚新建的演员排 ACTOR_SCRAPE, 返回入队条数; 开关关闭或演员已不存在时不排."""
    if not hot.actor_scraping.auto_scrape:
        return 0
    actors = [a for actor_id in actor_ids if (a := await repo.get_actor(actor_id)) is not None]
    ids = actors_needing_scrape(hot, actors)
    if not ids:
        return 0
    await repo.create_tasks(
        TaskType.ACTOR_SCRAPE,
        [ActorScrapePayload(actor_id=i) for i in ids],
        priority=ACTOR_FOLLOWUP_PRIORITY,
    )
    logger.info("new actor scrape enqueued", actor_ids=ids)
    return len(ids)


def make_actor_created_hook(repo: Repository, get_hot: Callable[[], HotSettings]):
    """给 ``Repository.set_actor_created_hook`` 用; 每次现读热配置, 热重载后开关立即生效."""

    async def hook(actor_ids: list[int]) -> None:
        await enqueue_new_actor_scrapes(repo, get_hot(), actor_ids)

    return hook
