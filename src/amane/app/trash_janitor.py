"""回收目录的后台清理: 启动后稍等一会儿, 之后每隔几小时按设置清理各库回收目录里到期或超容量的删除批次.

同一个定时循环还负责第一层来源库的维护事 (``run_sources_once``): 回收包超过 ``trash.retention_days`` 后真正删除,
超过 24 小时没提交的清理残留 ``.part`` 删除, 以及 ``sources.auto_purge`` 打开时的保留期清理 (每天最多一次);
以及按 ``logging`` 的保留设置清理日志目录 (``run_logs_once``, 见 ``observability/log_retention.py``).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from .. import failures  # (fork)
from ..db.holds import keeps_trash_batch
from ..db.models import TaskStatus
from ..library.recycle import side_trash_dirs
from ..library.trash_janitor import PurgeSummary, purge_expired
from ..observability import log_retention, shared_config  # (fork) shared_config
from ..utils.path import path_key
from .alerts import CODE_PROCESSING_HOLD_TRASH_KEPT

if TYPE_CHECKING:
    from ..config import ConfigManager
    from ..db.repository import Repository
    from ..handlers import LibraryTaskLocks
    from ..sources.purge import SourcesPurger
    from .alerts import AlertBoard

logger = structlog.get_logger()

FIRST_RUN_DELAY_SECONDS = 120.0
RUN_INTERVAL_SECONDS = 6 * 3600.0
_BYTES_PER_GB = 1024**3
_ACTIVE_STATUSES = [TaskStatus.QUEUED, TaskStatus.RUNNING]
_ACTIVE_LIMIT = 1_000_000


class TrashJanitor:
    """逐库清理. 与整理 / 删除任务共用同库锁: 锁被占用的库这一轮跳过, 不排队等."""

    def __init__(
        self,
        repo: Repository,
        config: ConfigManager,
        library_locks: LibraryTaskLocks,
        *,
        sources_purger: SourcesPurger | None = None,
        alerts: AlertBoard | None = None,
        forget_task_logs: Callable[[list[int]], None] | None = None,  # (fork) 数据管理页记住的日志大小
    ) -> None:
        self._repo = repo
        self._config = config
        self._library_locks = library_locks
        self._sources_purger = sources_purger
        self._alerts = alerts
        self._forget_task_logs = forget_task_logs
        self._shared_configs = 0  # (fork) 上次查过引用后剩下的共用设置副本数

    async def run_forever(self) -> None:
        await asyncio.sleep(FIRST_RUN_DELAY_SECONDS)
        while True:
            try:
                with failures.watch("trash_janitor", "回收站到期清理没做成"):
                    await self.run_once()
            except Exception:
                logger.warning("trash janitor round failed", exc_info=True)
            try:
                with failures.watch("sources_janitor", "来源库维护没做成"):
                    await self.run_sources_once()
            except Exception:
                logger.warning("sources janitor round failed", exc_info=True)
            try:
                with failures.watch("log_retention", "日志保留清理没做成"):
                    await self.run_logs_once()
            except Exception:
                logger.warning("log retention round failed", exc_info=True)
            try:  # (fork)
                with failures.watch("undo_retention", "修改记录到期清理没做成"):
                    await self.run_undo_once()
            except Exception:
                logger.warning("undo retention round failed", exc_info=True)
            await asyncio.sleep(RUN_INTERVAL_SECONDS)

    async def run_undo_once(self) -> None:  # (fork)
        """过期的修改记录与超容量的已恢复记录连留档一起清."""
        settings = self._config.hot.undo
        done = await self._repo.cleanup_undo(settings.retention_days, int(settings.max_gb * _BYTES_PER_GB))
        if done.records:
            logger.info("undo records purged", records=done.records, bytes=done.bytes)

    async def run_logs_once(self) -> log_retention.RetentionOutcome:
        """按日志保留设置清理一轮; 排队中与执行中任务的日志目录不动."""
        tasks = await self._repo.list_tasks(statuses=_ACTIVE_STATUSES, limit=_ACTIVE_LIMIT)
        active = {task.id for task in tasks if task.id is not None}
        tasks_dir = self._config.cold.log_dir / log_retention.TASKS_DIRNAME
        converted = await asyncio.to_thread(shared_config.convert, tasks_dir, active)  # (fork) 先转换再保留清理
        if self._forget_task_logs is not None:  # (fork)
            self._forget_task_logs(converted.task_ids)
        outcome = await asyncio.to_thread(
            log_retention.apply, self._config.cold.log_dir, self._config.hot.logging, active
        )
        if self._forget_task_logs is not None:  # (fork) 删到一半失败时目录修改时间可能不变
            self._forget_task_logs(log_retention.task_ids_of([*outcome.removed, *outcome.failed]))
        changed = bool(outcome.removed or outcome.failed or converted.converted)
        await asyncio.to_thread(self._tidy_shared_configs, tasks_dir, converted, changed=changed)  # (fork)
        return outcome

    def _tidy_shared_configs(self, tasks_dir: Path, converted: shared_config.ConvertOutcome, *, changed: bool) -> None:
        """(fork) 清没人用的共用设置副本. 要读全部 ``task.json``, 只在引用可能变少或副本变多时做."""
        count = shared_config.count(tasks_dir)
        swept = shared_config.SweepOutcome()
        if changed or count > self._shared_configs:
            swept = shared_config.sweep(tasks_dir)
            if swept.settled:
                self._shared_configs = swept.remaining
        else:
            self._shared_configs = count
        errors = converted.errors + len(swept.errors)
        if converted.converted or swept.removed or errors:
            logger.info(
                "task config copies tidied",
                converted=converted.converted,
                converted_bytes=converted.bytes,
                removed_shared=swept.removed,
                errors=errors,
            )

    async def run_sources_once(self) -> None:
        """来源库维护: 回收包到期删除; 自动清理开着时再跑一次保留期清理 (内部限每天一次). 各自失败只记日志."""
        purger = self._sources_purger
        if purger is None:
            return
        hot = self._config.hot
        try:
            with failures.watch("purge_expiry", "清除包到期删除没做成"):
                await purger.expire(trash_retention_days=hot.trash.retention_days)
        except Exception:
            logger.warning("sources purge package expiry failed", exc_info=True)
        try:
            with failures.watch("purge_parts", "半成品临时文件清理没做成"):
                await purger.cleanup_stale_parts()
        except Exception:
            logger.warning("sources purge stale part cleanup failed", exc_info=True)
        await purger.run_auto(
            enabled=hot.sources.auto_purge,
            retention_days=hot.sources.retention_days,
            scope=hot.sources.purge_scope,
        )

    def _report_kept(self, library_id: int, name: str, kept: list[str]) -> None:
        """(fork) 因暂停处理没自动清的回收批次列进告警栏, 由人处理."""
        key = f"processing_hold_trash:{library_id}"
        if kept:
            logger.warning("trash batches kept for processing hold", library_id=library_id, batches=kept)
        if self._alerts is None:
            return
        if not kept:
            self._alerts.clear(key)
            return
        self._alerts.raise_alert(
            key,
            CODE_PROCESSING_HOLD_TRASH_KEPT,
            "warning",
            library=name,
            count=str(len(kept)),
            detail=", ".join(sorted(kept)[:10]),
        )

    async def run_once(self) -> dict[int, PurgeSummary]:
        """跑一轮, 返回各库的清理结果 (没清理过的库不在其中)."""
        settings = self._config.hot.trash
        if settings.retention_days <= 0 and settings.max_gb <= 0:
            return {}
        results: dict[int, PurgeSummary] = {}
        keys = await self._repo.processing_hold_keys()  # (fork) 读不出标记时抛异常, 这一轮什么都不删
        keep = partial(keeps_trash_batch, keys=keys) if keys else None
        for library in await self._repo.list_libraries():
            if library.id is None:
                continue
            lock = await self._library_locks.get(library.id)
            if lock.locked():
                continue
            async with lock:
                summary = PurgeSummary()
                for root in library.roots:  # (fork) 每个文件夹各有回收目录
                    part = await purge_expired(
                        Path(root),
                        retention_days=settings.retention_days,
                        max_bytes=int(settings.max_gb * _BYTES_PER_GB),
                        keep=keep,
                    )
                    summary.batches += part.batches
                    summary.bytes += part.bytes
                    summary.failed.extend(part.failed)
                    summary.kept.extend(part.kept)
                self._report_kept(library.id, library.name, summary.kept)  # (fork)
            if summary.batches or summary.failed:
                results[library.id] = summary
                logger.info(
                    "trash purged by retention",
                    library_id=library.id,
                    batches=summary.batches,
                    bytes=summary.bytes,
                    failed=len(summary.failed),
                )
        await self._purge_side_trash(settings.retention_days, keep)
        return results

    async def _purge_side_trash(self, retention_days: int, keep: Callable[[list[str]], bool] | None) -> None:
        """(fork) 库根之外的回收目录 (链接树旁的): 只按保留天数清有台账的批次; 暂停处理的片照样不动."""
        if retention_days <= 0:
            return
        roots = {path_key(root) for library in await self._repo.list_libraries() for root in library.roots}
        total = PurgeSummary()
        for trash_dir in await asyncio.to_thread(side_trash_dirs):
            if path_key(trash_dir.parent) in roots:
                continue
            part = await purge_expired(
                trash_dir.parent, retention_days=retention_days, max_bytes=0, keep=keep, ledger_only=True
            )
            total.batches += part.batches
            total.bytes += part.bytes
            total.failed.extend(part.failed)
            total.kept.extend(f"{trash_dir.parent.name}/{name}" for name in part.kept)
        self._report_kept(0, "库外的链接目录", total.kept)
        if total.batches or total.failed:
            logger.info(
                "side trash purged by retention", batches=total.batches, bytes=total.bytes, failed=len(total.failed)
            )
