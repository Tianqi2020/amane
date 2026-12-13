"""PERFORMER_FLAG_SYNC (fork): 同步竿あり演员名单来源 (av-somurie / NHpedia) 到 ``performer-lists.db``, 然后重算标记.

只经 ``POST /api/performer-flag/sync`` (手动) 与定时循环 (``performer_flag.auto``) 提交. 不改文件、不弃置, 只写名单来源库与主库里的标记表.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..crawlers.http import HttpClient
from ..db.models import TaskType
from ..performer_flag.fetch import MIN_INTERVAL, HostFetcher, SyncStopped
from ..performer_flag.service import recompute
from ..performer_flag.store import ListStore
from ..performer_flag.sync import SyncReport, sync_av_somurie, sync_nhpedia
from .hot_source import HotSource
from .models import PerformerFlagSyncPayload, PerformerFlagSyncResult
from .protocol import FollowupTask, TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..crawlers.r18dev import R18Database
    from ..db.repository import Repository
    from ..net.http import WebClient

logger = structlog.get_logger()

__all__ = [
    "PerformerFlagSyncHandler",
    "PerformerFlagSyncPayload",
    "PerformerFlagSyncResult",
    "performer_flag_followups",
]

PERFORMER_FLAG_PRIORITY = -2
"""刮削后的重算后继优先级: 低于刮削与一般任务."""

STORE_FILENAME = "performer-lists.db"
SOMURIE_HOST = "main.av-somurie.xyz"
NHPEDIA_HOST = "seesaawiki.jp"


class PerformerFlagSyncHandler(TaskHandler[PerformerFlagSyncPayload, PerformerFlagSyncResult]):
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        web_client: WebClient,
        *,
        data_dir: Path | None,
        hot_source: HotSource | None = None,
        r18_db: R18Database | None = None,
    ) -> None:
        super().__init__(payload_t=PerformerFlagSyncPayload, result_t=PerformerFlagSyncResult)
        self._repo = repo
        self._data_dir = data_dir
        self._hot = hot
        self._web_client = web_client
        self._hot_source = hot_source
        self._r18_db = r18_db

    async def handle(self, payload: PerformerFlagSyncPayload) -> TaskResult[PerformerFlagSyncResult]:
        if self._data_dir is None:
            return TaskResult(False, error="没有数据目录, 无法保存名单来源库")
        cfg = (self._hot_source.hot() if self._hot_source is not None else self._hot).performer_flag
        if not cfg.enabled:
            return TaskResult(False, error="竿あり演员标记未启用")
        store = ListStore(self._data_dir / STORE_FILENAME)
        report = SyncReport()
        try:
            if not payload.recompute_only:
                await self._sync(
                    cfg.av_somurie, cfg.nhpedia, cfg.nhpedia_pages_per_run, cfg.nhpedia_refresh_days, store, report
                )
            stats = await recompute(
                self._repo, store, r18=self._r18_db, metadata_ids=payload.metadata_ids, actor_ids=payload.actor_ids
            )
        finally:
            await store.close()
        result = PerformerFlagSyncResult(
            av_somurie_posts=report.av_somurie_posts,
            av_somurie_actors=report.av_somurie_actors,
            av_somurie_works=report.av_somurie_works,
            nhpedia_listed=report.nhpedia_listed,
            nhpedia_fetched=report.nhpedia_fetched,
            nhpedia_pending=report.nhpedia_pending,
            nhpedia_missing=report.nhpedia_missing,
            requests=report.requests,
            stopped=report.stopped,
            films=dict(stats.films),
            actors=dict(stats.actors),
            films_judged=stats.films_judged,
            actors_judged=stats.actors_judged,
        )
        return TaskResult(True, result=result)

    async def _sync(
        self,
        use_somurie: bool,
        use_nhpedia: bool,
        pages: int,
        refresh_days: int,
        store: ListStore,
        report: SyncReport,
    ) -> None:
        web = (self._hot_source.web_client() if self._hot_source is not None else None) or self._web_client
        if web is None:
            report.warnings.append("网络栈未就绪")
            report.stopped = "网络栈未就绪"
            return
        client = HttpClient(web=web, browser=None)
        try:
            if use_somurie:
                fetcher = HostFetcher(client, SOMURIE_HOST, interval=MIN_INTERVAL)
                try:
                    await sync_av_somurie(fetcher, store, report)
                finally:
                    report.requests += fetcher.requests
            if use_nhpedia:
                fetcher = HostFetcher(client, NHPEDIA_HOST, interval=MIN_INTERVAL)
                try:
                    await sync_nhpedia(
                        fetcher,
                        store,
                        report,
                        pages_per_run=pages,
                        refresh_days=refresh_days,
                        progress=self.report_progress,
                    )
                finally:
                    report.requests += fetcher.requests
        except SyncStopped as exc:
            # 被挡住就整体停下: 不重试, 已写入的保留, 下次同步再来.
            logger.warning("performer flag sync stopped", url=exc.url, reason=exc.reason, status=exc.status)
            report.stopped = str(exc)


def performer_flag_followups(
    hot: HotSettings, *, metadata_id: int | None = None, actor_id: int | None = None
) -> list[FollowupTask]:
    """影片 / 演员刮削保存后的重算后继 (只重算相关的几部与演员); 未启用时不入队."""
    if not hot.performer_flag.enabled or (metadata_id is None and actor_id is None):
        return []
    payload = PerformerFlagSyncPayload(
        recompute_only=True,
        metadata_ids=[] if metadata_id is None else [metadata_id],
        actor_ids=[] if actor_id is None else [actor_id],
    )
    key = f"performer-flag:m{metadata_id}" if metadata_id is not None else f"performer-flag:a{actor_id}"
    return [
        FollowupTask(
            key=key,
            task_type=TaskType.PERFORMER_FLAG_SYNC,
            payload=payload.model_dump(mode="json"),
            priority=PERFORMER_FLAG_PRIORITY,
        )
    ]
