"""演员刮削的自动入队: 与影片刮削后继 (``ScrapeHandler._actor_scrape_followups``) 共用同一套开关与条件.

- 刮削路径: 刮削任务的后继排 (``actors_needing_scrape``).
- 其它新建演员的入口 (审核重试、手动改演员、合并撤销重建等): ``Repository`` 在写事务提交前、同一事务里排
  (``db/repos/tasks.py::_enqueue_created_actors``, 开关由运行时经 ``set_actor_scrape_gate`` 挂接).
- 兜底: 启动时 ``sweep_unscraped_actors`` 给漏网的演员补排.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import structlog

from ..db.repos.tasks import ACTOR_FOLLOWUP_PRIORITY
from ..db.task_group_context import as_system_origin
from ..enums import TaskType
from ..parsing.placeholder import is_placeholder
from ..sources.actor_answers import miss_ttl  # (fork)
from .actor_stage_name import is_actor_scraped
from .models import ActorScrapePayload

if TYPE_CHECKING:
    from collections.abc import Iterable

    from ..config import HotSettings
    from ..db.models import Actor
    from ..db.repository import Repository

logger = structlog.get_logger()

#: 只有失败任务的演员, 最后一次失败超过这么久才在启动时重排.
FAILED_RETRY_AFTER = timedelta(days=7)

__all__ = ["ACTOR_FOLLOWUP_PRIORITY", "FAILED_RETRY_AFTER", "actors_needing_scrape", "sweep_unscraped_actors"]


def actors_needing_scrape(hot: HotSettings, actors: Iterable[Actor], *, now: datetime | None = None) -> list[int]:
    """``actor_scraping.auto_scrape`` 开着时, 返回还没有站点快照的演员 id; 关着返回空.

    (Q234 / Q236) 不排: 名字是来源占位符的 (``-`` / ``---`` / ``[[]]`` ...: 不是人, 没有可刮的页面); 近期刚刮过 (``FAILED_RETRY_AFTER`` 内,
    成败都记 ``last_scraped_at``) 的: 所有站都没资料的演员刮完仍没有快照, 不拦的话每部带他的影片刮完都会再排一次他.
    """
    if not hot.actor_scraping.auto_scrape:
        return []
    stamp = (now or datetime.now(UTC)).replace(tzinfo=None)
    return [
        a.id
        for a in actors
        if a.id is not None
        and not is_actor_scraped(a.raw)
        and not is_placeholder(a.name)
        and not (a.last_scraped_at is not None and stamp - a.last_scraped_at.replace(tzinfo=None) < FAILED_RETRY_AFTER)
    ]


async def sweep_unscraped_actors(repo: Repository, hot: HotSettings) -> int:
    """启动兜底: 没有任何站点快照、也没有已安排过的演员任务 (失败满 7 天的可重排) 的演员补排 ACTOR_SCRAPE, 返回补排条数; 开关关着不排.

    (fork) 任务记录清掉后按 ``last_scraped_at`` 拦 (期限同演员「没有」, ``sources/actor_answers.py::miss_ttl``)."""
    if not hot.actor_scraping.auto_scrape:
        return 0
    actor_ids = await repo.list_actor_ids_needing_scrape(
        failed_retry_after=FAILED_RETRY_AFTER,
        now=datetime.now(UTC).replace(tzinfo=None),
        scraped_within=miss_ttl(hot.actor_scraping.cache_max_age_days),  # (fork)
    )
    if not actor_ids:
        return 0
    with as_system_origin():
        await repo.create_tasks(
            TaskType.ACTOR_SCRAPE,
            [ActorScrapePayload(actor_id=i, no_organize=True) for i in actor_ids],  # (fork) 自动排的不带整理
            priority=ACTOR_FOLLOWUP_PRIORITY,
        )
    logger.info("unscraped actors enqueued at startup", count=len(actor_ids))
    return len(actor_ids)
