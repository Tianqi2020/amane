"""PERFORMER_FLAG_SYNC / PERFORMER_FLAG_RECOMPUTE (fork): 变性 / 伪娘类演员标记.

- SYNC: 同步演员名单来源 (av-somurie / NHpedia) 到 ``performer-lists.db``, 完成后另排一条 RECOMPUTE (本任务不算标记);
  只经 ``POST /api/performer-flag/sync`` (手动) 与定时循环 (``performer_flag.auto``) 提交.
- RECOMPUTE: 只用已存的名单重算 (一律全量). 刮削 / 演员刮削保存后与改别名后只记「待重算」, 由 ``performer_flag.auto`` 循环按
  「最短间隔」设置排队; 全进程内同时只有一个重算在算 (``service.recompute`` 的锁, 开跑后才读名单), 同步与重算不会互相覆盖.

不改文件、不弃置, 只写名单来源库与主库里的标记表.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from .. import failures, task_issues  # (fork)
from ..crawlers.http import HttpClient
from ..performer_flag.fetch import MIN_INTERVAL, HostFetcher, PageMissing, SyncStopped
from ..performer_flag.judge import FlagRules
from ..performer_flag.service import recompute
from ..performer_flag.store import ListStore
from ..performer_flag.sync import SyncReport, sync_av_somurie, sync_nhpedia
from .hot_source import HotSource
from .models import (
    PerformerFlagRecomputePayload,
    PerformerFlagRecomputeResult,
    PerformerFlagSyncPayload,
    PerformerFlagSyncResult,
)
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..crawlers.r18dev import R18Database
    from ..db.repository import Repository
    from ..net.http import WebClient

logger = structlog.get_logger()

__all__ = [
    "PerformerFlagRecomputeHandler",
    "PerformerFlagRecomputePayload",
    "PerformerFlagRecomputeResult",
    "PerformerFlagSyncHandler",
    "PerformerFlagSyncPayload",
    "PerformerFlagSyncResult",
    "queue_performer_flag_recompute",
]

STORE_FILENAME = "performer-lists.db"
PENDING_FILENAME = "performer-flag-pending"
"""「标记待重算」的标记文件 (数据目录下), 见 ``Repository.mark_performer_flags_pending``."""
SOMURIE_HOST = "main.av-somurie.xyz"
NHPEDIA_HOST = "seesaawiki.jp"


def _report_missing_site(site: str, exc: PageMissing, report: SyncReport) -> None:
    """(fork, Q620) 来源的索引类页面 404: 说清哪个站、哪一页、接下来怎样, 别的来源照常."""
    reason = "要取的名单页面不存在 (404), 这次跳过这个站; 已有的名单保留, 下次同步再试"
    report.stopped, report.stopped_url = f"{site}: {reason}", exc.url
    logger.warning("performer flag source page missing", site=site, url=exc.url)
    task_issues.warn("同步演员名单", site, f"{reason}: {exc.url}")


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
            return TaskResult(True, result=PerformerFlagSyncResult(skipped="变性 / 伪娘类演员标记未启用"))
        store = ListStore(self._data_dir / STORE_FILENAME)
        report = SyncReport()
        try:
            if not payload.recompute_only:
                await self._sync(
                    cfg.av_somurie,
                    cfg.nhpedia,
                    cfg.nhpedia_pages_per_run,
                    cfg.nhpedia_refresh_days,
                    store,
                    report,
                    somurie_min_kept_ratio=cfg.av_somurie_min_kept_ratio,
                )
        finally:
            await store.close()
        # 同步写了名单, 标记要重算; 另排一条任务做 (不在本任务里算, 与别的重算互不覆盖).
        queued = False
        try:
            await self._repo.queue_performer_flag_recompute()
            queued = True
        except Exception:
            logger.warning("performer flag recompute enqueue failed", exc_info=True)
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
            stopped_url=report.stopped_url,
            recompute_queued=queued,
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
        *,
        somurie_min_kept_ratio: float,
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
                    await sync_av_somurie(fetcher, store, report, min_kept_ratio=somurie_min_kept_ratio)
                except PageMissing as exc:
                    _report_missing_site("av-somurie", exc, report)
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
                except PageMissing as exc:  # 单个演员页 404 在里面处理了, 漏出来的是索引页
                    _report_missing_site("NHpedia", exc, report)
                finally:
                    report.requests += fetcher.requests
        except SyncStopped as exc:
            # 被挡住就整体停下: 不重试, 已写入的保留, 下次同步再来.
            logger.warning("performer flag sync stopped", url=exc.url, reason=exc.reason, status=exc.status)


class PerformerFlagRecomputeHandler(TaskHandler[PerformerFlagRecomputePayload, PerformerFlagRecomputeResult]):
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        *,
        data_dir: Path | None,
        hot_source: HotSource | None = None,
        r18_db: R18Database | None = None,
    ) -> None:
        super().__init__(payload_t=PerformerFlagRecomputePayload, result_t=PerformerFlagRecomputeResult)
        self._repo = repo
        self._data_dir = data_dir
        self._hot = hot
        self._hot_source = hot_source
        self._r18_db = r18_db
        self._last_digest: str | None = None
        """上次重算用的输入摘要 (进程内): 输入没变就跳过 (``recompute`` 的 ``last_digest``); 重启后第一次一定重算."""

    async def handle(self, payload: PerformerFlagRecomputePayload) -> TaskResult[PerformerFlagRecomputeResult]:
        cfg = (self._hot_source.hot() if self._hot_source is not None else self._hot).performer_flag
        if not cfg.enabled:
            # 关了功能时已排队的重算不算失败: 标「已跳过」.
            return TaskResult(True, result=PerformerFlagRecomputeResult(skipped="变性 / 伪娘类演员标记未启用"))
        if self._data_dir is None:
            return TaskResult(False, error="没有数据目录, 无法读取名单来源库")
        store = ListStore(self._data_dir / STORE_FILENAME)
        claimed = False

        def claim() -> None:
            # 拿到重算锁、读数据之前才清「待重算」: 排队中被取消 / 跳过的任务不会吞掉标记.
            nonlocal claimed
            self._repo.clear_performer_flags_pending()
            claimed = True

        try:
            stats = await recompute(
                self._repo,
                store,
                r18=self._r18_db,
                on_locked=claim,
                rules=FlagRules(
                    min_common_works=cfg.min_common_works,
                    min_common_ratio=cfg.min_common_ratio,
                    small_entry_max_works=cfg.small_entry_max_works,
                    short_name_max_len=cfg.short_name_max_len,
                ),
                last_digest=self._last_digest,
            )
        except BaseException:
            # 失败或被取消: 认领过的标记写回, 下一轮按最短间隔再排.
            if claimed:
                self._repo.mark_performer_flags_pending()
            raise
        finally:
            await store.close()
        if stats.unchanged:
            logger.info("performer flag recompute skipped, inputs unchanged", films=stats.films_judged)
            return TaskResult(
                True,
                result=PerformerFlagRecomputeResult(
                    films_judged=stats.films_judged,
                    actors_judged=stats.actors_judged,
                    skipped="输入没变, 沿用上次的标记",
                ),
            )
        self._last_digest = stats.digest or None
        return TaskResult(
            True,
            result=PerformerFlagRecomputeResult(
                films=dict(stats.films),
                actors=dict(stats.actors),
                films_judged=stats.films_judged,
                actors_judged=stats.actors_judged,
            ),
        )


async def queue_performer_flag_recompute(
    repo: Repository, hot: HotSettings, *, metadata_id: int | None = None, actor_id: int | None = None
) -> None:
    """影片 / 演员刮削保存后记一笔「待重算」 (只写一个标记文件; 重算按最短间隔另排, 见 ``performer_flag.auto``); 未启用时不记.
    失败只记 warning, 不影响刮削结果."""
    if not hot.performer_flag.enabled or (metadata_id is None and actor_id is None):
        return
    try:
        with failures.watch("performer_flag_queue", "演员类别的待重算标记没记"):
            repo.mark_performer_flags_pending()
    except Exception:
        logger.warning("performer flag pending mark failed", exc_info=True)
