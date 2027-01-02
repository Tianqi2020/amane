"""组装并启停完整运行时 (无 FastAPI). HTTP lifespan 将 runtime 写入 ``app.state.runtime``; CLI/测试可直接 ``await start_app()``."""

from __future__ import annotations

import asyncio
import hashlib
from collections import Counter
from contextlib import suppress  # (fork)
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from .. import failures, startup_error  # (fork)
from ..agent import AgentService, ResultCache
from ..api.access_generation import AccessGeneration, load_access, retract_after_reuse  # (fork)
from ..api.support.inline_task import cancel_inline_tasks  # (fork)
from ..api.ui_session import UiSessionService  # (fork)
from ..api.unattended import UnattendedService  # (fork)
from ..build_info import code_version
from ..cloud115.connection import ConnectionHub  # (fork)
from ..cloud115.jobs.service import JobService  # (fork)
from ..cloud115.repack.service import RepackService  # (fork)
from ..compilation.auto import CompilationAuto  # (fork)
from ..compilation.sound.service import SoundService  # (fork)
from ..concurrency import stall  # (fork, Q425)
from ..config import SAFE_DIRS_ALLOW_ALL, ColdSettings, ConfigManager, HotSettings
from ..config.access import log_access_policy  # (fork) 允许访问的网段
from ..config.source_guard import ensure_outside_source_checkout  # (fork)
from ..config.token import API_TOKEN_FILE, IMAGE_TOKEN_FILE, resolve_api_token, resolve_image_token
from ..connections.log import connection_log
from ..crawlers.r18dev_version import db_import_record  # (fork)
from ..db.embeddings import EmbeddingStore
from ..db.engine import create_async_engine_from_path
from ..db.pool import pool_limits  # (fork)
from ..db.profiling import DbLogPolicy
from ..db.raw_archive import ARCHIVE_DIRNAME, set_archive_dir
from ..db.repository import Repository
from ..db.task_group_context import as_system_origin
from ..dependencies.registry import build_dependency_service  # (fork)
from ..downloads.auto import DownloadsAuto  # (fork)
from ..enums import MetadataField
from ..events import EventBus
from ..forum.auto import ForumAuto  # (fork)
from ..forum.hub import ForumHub  # (fork)
from ..handlers import (
    LegacyCleanupStore,
    LibraryTaskLocks,
    release_retry,  # (fork)
)
from ..handlers.actor_enqueue import sweep_unscraped_actors
from ..handlers.actor_first_fetch import note_past_first_fetch_failures, requeue_unsent_failures  # (fork)
from ..handlers.actor_javdb_gate import cancel_unneeded_followups  # (fork)
from ..handlers.actor_retry import requeue_lost_requests, requeue_workless_xslist, retrying_sites  # (fork)
from ..handlers.actor_site_backfill import (
    align_site_backfill_priority,  # (fork)
    queue_avbase_credit_backfill,
    queue_avbase_renamed_backfill,
    sync_new_profile_sites,
)
from ..handlers.cloud115_stale import cancel_unreviewed_applies
from ..handlers.discard_keys import backfill_discard_key_ids
from ..handlers.duration_review import check_durations, restore_held_organize
from ..handlers.facet_rule_rerun import FacetRuleRerun  # (fork)
from ..handlers.file import companion_targets, reconcile_organize_intents
from ..handlers.genre_canon import tag_target  # (fork)
from ..handlers.genre_manual_audit import settle_manual_genre_mappings  # (fork)
from ..handlers.op_recovery import offline_count, recover_interrupted_ops
from ..handlers.rescue_failures import resolve_filled_elsewhere, resolve_never_asked  # (fork)
from ..handlers.scan_duplicates import cancel_scan_alert_rebuilds, request_scan_alert_rebuild
from ..handlers.scrape import set_alert_sink
from ..handlers.translation_rejudge import rejudge_translations  # (fork)
from ..handlers.translation_rekey import rekey_translation_cache  # (fork)
from ..handlers.video_info_backfill import queue_subtitle_rejudge  # (fork)
from ..javlibrary_sync.auto import JavlibrarySyncAuto  # (fork)
from ..library import InventoryStore, op_intents
from ..library.discard_export import sweep_leftovers  # (fork)
from ..library.journal import ChangeJournal, journal_path_for, set_journal
from ..library.outputs import OUTPUTS_DB_NAME, OutputsStore, film_number_reader, get_outputs, set_outputs
from ..library.rar import rar_warnings  # (fork)
from ..library.recycle import configure_side_trash  # (fork)
from ..lineage import runtime as lineage_runtime
from ..lineage.cast_backfill import queue_cast_backfill  # (fork)
from ..lineage.store import LINEAGE_DB_NAME, LineageStore
from ..llm import TranslationCache, TranslationCoalescer
from ..llm.availability import translation_gate
from ..llm.local_service import LocalServiceManager
from ..llm.rulings import RulingStore
from ..llm.service_process import pid_alive
from ..localized_names.auto import NameLocalizeAuto  # (fork)
from ..media import ResourceStore
from ..media.daily_upkeep import daily_image_upkeep  # (fork)
from ..media.discard_data import DeleteStores, finish_pending_deletes, migrate_discarded_resources
from ..media.image_upkeep import run_image_upkeep  # (fork)
from ..media.trailer_retention import (
    begin_sweep_shutdown,
    cancel_background_sweeps,
    reset_sweep_throttle,
    schedule_trailer_sweep,
    sweep_test_mode_state,
)
from ..net.mihomo_program import ensure_mihomo  # (fork)
from ..net.proxy_pool import ExitHealth  # (fork) 代理池
from ..net.site_session import STATE_FILE, SessionStore
from ..net.surfshark import node_catalog  # (fork)
from ..net.surfshark_line import NodeLine, attach_node_line, close_node_line  # (fork) Surfshark 节点
from ..observability import get_task_id, note_interrupted, setup_logging
from ..observability.log_queue import enable_log_queue  # (fork)
from ..observability.loop_watch import watch_event_loop  # (fork)
from ..observability.rotation import log_inventory  # (fork)
from ..performer_flag.auto import PerformerFlagAutoSync  # (fork)
from ..playback import PlaybackFactory, PlaybackState
from ..plugins.manager import PluginManager
from ..release import ReleaseChecker
from ..scheduler import pause_state  # (fork)
from ..scheduler.auto_dedup_retry import AutoDedupRetry  # (fork)
from ..scheduler.auto_model_rerun import AutoModelRerun  # (fork)
from ..scheduler.auto_retranslate import AutoRetranslate  # (fork)
from ..scheduler.cron import CronScheduler
from ..scheduler.feeds import FeedService
from ..scheduler.interactive import align_queued_priorities  # (fork) 交互任务提档
from ..scheduler.interrupted import alert_interrupted, alert_organize_dropped, schedule_tmp_cleanup  # (fork)
from ..scheduler.orphan_sweep import OrphanSweep, request_on_groups  # (fork)
from ..scheduler.outputs_stale_auto import OutputsStaleAuto  # (fork)
from ..scheduler.post_batch_dedup import PostBatchDedup, settled_hooks  # (fork)
from ..scheduler.retry_counts import FILE_NAME as RETRY_COUNTS_FILE
from ..scheduler.retry_counts import RetryCounts  # (fork)
from ..scheduler.revive import revive_transient_failed, swap_start_stamp  # (fork)
from ..scheduler.service import WatcherService
from ..scheduler.watcher import watcher_observer_timeout  # (fork) 轮询间隔
from ..scheduler.worker import (
    INTERRUPT_GRACE_SECONDS,
    MAX_INTERRUPTS,
    REQUEUE_ON_SHUTDOWN,
    RESTART_COUNTED,
    AsyncWorker,
)
from ..semantic import SemanticService
from ..sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore
from ..sources import runtime as sources_runtime
from ..sources.owner_fill import fill_snapshot_owners  # (fork)
from ..sources.purge import SourcesPurger
from ..sources.reparse_sync import sync_all_reparsed  # (fork)
from ..transcode.service import TranscodeService  # (fork)
from ..utils.random_logging import run_random_logging
from ..utils.replace import sweep_stale_tmp  # (fork)
from .alerts import (
    AlertBoard,
    broadcast_changes,
    corner_pending_listener,
    login_state_listener,
    node_problem_listener,  # (fork)
    raise_recovery_alert,
    refresh_dependency_alerts,
    suspension_listener,
)
from .backup_janitor import (  # (fork)
    register_backup_cleanup,
    report_partial_backups,
    run_backup_cleanup_daily,
    run_daily_backup,
    stop_backup_cleanup,
    watch_backup_cleanup,
)
from .instance_lock import DataDirInUse, InstanceLock
from .instance_lock import acquire as acquire_instance_lock
from .proxy_failure_cache import ProxyFailureCache
from .recompute_worker import worker_main  # (fork)
from .resume import restart_unfinished, snapshot_unfinished, summarize_unfinished
from .runtime import (
    AppRuntime,
    LiveHotSource,
    bind_hot_readers,
    build_handlers,
    build_network_stack,
    build_r18_db,
    data_pack_rehold,
    make_cookie_persister,
    unavailable_sites_of,
)
from .series_backfill import backfill_series_state  # (fork)
from .stall_monitor import watch_library_io  # (fork, Q425)
from .startup_steps import StartupSteps  # (fork)
from .task_log_usage import TaskLogUsageCache  # (fork)
from .trash_janitor import TrashJanitor

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.ext.asyncio import AsyncEngine

    from .data_usage.models import DataUsagePart  # (fork)
    from .data_usage.scan import SharedScan  # (fork)

logger = structlog.get_logger()


def _token_log_fields(env_value: str | None, file_path: Path, token: str) -> dict[str, str]:
    """token 的日志字段: 来源 (env / file)、文件路径、指纹; 不含原值."""
    fingerprint = hashlib.sha256(token.encode()).hexdigest()[:8]
    if env_value:
        return {"source": "env", "fingerprint": fingerprint}
    return {"source": "file", "path": str(file_path), "fingerprint": fingerprint}


def build_safe_dirs(cold: ColdSettings, repo_watch_paths: list[str]) -> list[Path] | None:
    """计算文件浏览器 / 路径模板的可信目录边界.

    优先级: ``ALLOW_ALL`` (无限制, 返回 None) > ``AMANE_SAFE_DIRS`` 路径列表 > 启动时已有 library 路径.
    返回空列表表示已配置但没有可用根 (调用方应拒绝路径), 与 None 不同.
    """
    explicit = cold.safe_dirs
    if explicit == SAFE_DIRS_ALLOW_ALL:
        return None
    if explicit is not None:
        return [d.expanduser().resolve() for d in explicit if d.expanduser().resolve().is_dir()]

    dirs: set[Path] = set()
    for wp_path in repo_watch_paths:
        p = Path(wp_path).resolve()
        if p.is_dir():
            dirs.add(p)
    return list(dirs)


async def label_legacy_translations(repo: Repository, cache: TranslationCache) -> None:
    """译文缓存升到 v2 后, 旧行的模型是空的: 刮削来历里翻译阶段记的模型全库只有一个时, 旧行标成它 (依据 ``inferred_provenance``);
    不唯一就保持 ``unknown``. 只跑一次; 失败只记日志, 不挡启动."""
    try:
        with failures.startup("legacy_translation_label", "启动时给旧译文缓存标模型没做成"):
            if not await cache.legacy_label_pending():
                return  # (fork) 标过了就不查刮削来历 (那一步每次启动要半秒)
            models = await repo.translate_stage_models()
            labelled = await cache.label_legacy_models(models)
    except Exception:
        logger.error("labelling legacy translations failed", exc_info=True)
        return
    if labelled:
        logger.info("legacy translations labelled", rows=labelled, models=sorted(models))


async def rekey_translations(repo: Repository, cache: TranslationCache, hot: HotSettings) -> None:
    """(fork, Q570) 译文缓存的旧行按原文补一份键, 只跑一次; 失败只记日志, 不挡启动 (旧行照旧按送翻译写法认)."""
    try:
        with failures.startup("translation_rekey", "启动时旧译文缓存没按原文补键"):
            target = hot.scraping.field_language.get(MetadataField.PLOT)
            result = await rekey_translation_cache(repo, cache, target)
    except Exception:
        logger.error("rekeying translation cache failed", exc_info=True)
        return
    if result is not None:
        logger.info("translation cache rekeyed", **result)


async def _fill_output_numbers(store: OutputsStore, db_path: Path) -> None:
    """(fork) 成果清单以前记的行里影片番号是空的, 启动后在后台补上 (不拖启动); 读写失败只记日志."""
    try:
        if filled := await asyncio.to_thread(store.fill_missing_numbers, db_path):
            logger.info("outputs rows filled with film numbers", rows=filled)
    except Exception as exc:
        logger.warning("outputs number backfill failed", exc_info=True)
        failures.note("startup:outputs_numbers", "成果清单补番号没做成", exc, threshold=1, hint=failures.NEXT_START)


def _report_crash(task: asyncio.Task[Any]) -> None:
    """(fork) 后台任务中途崩了当场进告警栏; 以前要到关停时才记一条日志."""
    if task.cancelled() or (error := task.exception()) is None:
        return
    logger.error("background task crashed", exc_info=error)
    failures.note(
        f"background_task:{task.get_name()}",
        "一个后台任务出错停了",
        error,
        threshold=1,
        hint="重启程序后恢复; 一直出现请看日志",
    )


async def _finish(task: asyncio.Task[Any]) -> None:
    """(fork) 取消并等一个后台任务结束; 它抛过的错只记日志."""
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.error("background task had failed", exc_info=True)


@dataclass
class AppSession:
    runtime: AppRuntime
    _engine: AsyncEngine
    _cron_scheduler: CronScheduler
    _cron_task: asyncio.Task[None]
    _feed_service: FeedService
    _feed_task: asyncio.Task[None]
    _emitter_task: asyncio.Task[None] | None = field(default=None, repr=False)
    _janitor_task: asyncio.Task[None] | None = field(default=None, repr=False)
    _scan_alert_task: asyncio.Task[None] | None = field(default=None, repr=False)
    _reparse_backfill_task: asyncio.Task[None] | None = field(default=None, repr=False)  # (fork)
    _facet_check_task: asyncio.Task[None] | None = field(default=None, repr=False)  # (fork)
    _outputs_fill_task: asyncio.Task[None] | None = field(default=None, repr=False)  # (fork)
    _performer_flag_task: asyncio.Task[None] | None = field(default=None, repr=False)  # (fork)
    _compilation_task: asyncio.Task[None] | None = field(default=None, repr=False)  # (fork)
    _javlibrary_sync_task: asyncio.Task[None] | None = field(default=None, repr=False)  # (fork)
    _forum_task: asyncio.Task[None] | None = field(default=None, repr=False)  # (fork)
    _downloads_task: asyncio.Task[None] | None = field(default=None, repr=False)  # (fork)
    _retranslate_task: asyncio.Task[None] | None = field(default=None, repr=False)  # (fork)
    _dedup_retry_task: asyncio.Task[None] | None = field(default=None, repr=False)  # (fork)
    _model_rerun_task: asyncio.Task[None] | None = field(default=None, repr=False)  # (fork)
    _rejudge_task: asyncio.Task[None] | None = field(default=None, repr=False)  # (fork)
    _orphan_sweep_task: asyncio.Task[None] | None = field(default=None, repr=False)  # (fork)
    _name_localize_task: asyncio.Task[None] | None = field(default=None, repr=False)  # (fork)
    _loop_watch_task: asyncio.Task[None] | None = field(default=None, repr=False)  # (fork)
    _library_io_task: asyncio.Task[None] | None = field(default=None, repr=False)  # (fork, Q425)
    _image_upkeep_task: asyncio.Task[None] | None = field(default=None, repr=False)  # (fork)
    _backup_cleanup_task: asyncio.Task[None] | None = field(default=None, repr=False)  # (fork)
    _instance_lock: InstanceLock | None = field(default=None, repr=False)  # (fork) 数据目录单实例锁

    async def aclose(self) -> None:
        logger.info("shutting down amane service")
        begin_sweep_shutdown()  # 此后结束的整理不再安排清理; 已在跑的等 stop_workers 之后再取消
        await cancel_inline_tasks(self.runtime.repo)  # (fork) 请求内转后台的计算; 残留行由 stop_workers 清扫
        await self.runtime.event_bus.close_all()
        if self._emitter_task is not None:
            await _finish(self._emitter_task)
        if self._performer_flag_task is not None:  # (fork)
            await _finish(self._performer_flag_task)
        if self._compilation_task is not None:  # (fork)
            await _finish(self._compilation_task)
        if self._javlibrary_sync_task is not None:  # (fork)
            await _finish(self._javlibrary_sync_task)
        if self._forum_task is not None:  # (fork)
            await _finish(self._forum_task)
        if self._downloads_task is not None:  # (fork)
            await _finish(self._downloads_task)
        if self._retranslate_task is not None:  # (fork)
            await _finish(self._retranslate_task)
        if self._dedup_retry_task is not None:  # (fork)
            await _finish(self._dedup_retry_task)
        if self._rejudge_task is not None:  # (fork)
            await _finish(self._rejudge_task)
        if self._model_rerun_task is not None:  # (fork)
            await _finish(self._model_rerun_task)
        if self._orphan_sweep_task is not None:  # (fork)
            await _finish(self._orphan_sweep_task)
        if self._name_localize_task is not None:  # (fork)
            await _finish(self._name_localize_task)
        if self._loop_watch_task is not None:  # (fork)
            await _finish(self._loop_watch_task)
        if self._library_io_task is not None:  # (fork, Q425)
            await _finish(self._library_io_task)
            stall.use_limit(None)
        if self._image_upkeep_task is not None:  # (fork)
            await _finish(self._image_upkeep_task)
        if self._backup_cleanup_task is not None:  # (fork)
            await _finish(self._backup_cleanup_task)
            await stop_backup_cleanup()
        if self._janitor_task is not None:
            await _finish(self._janitor_task)
        if self._reparse_backfill_task is not None:  # (fork) 进度按批记着, 下次接着做
            await _finish(self._reparse_backfill_task)
        if self._facet_check_task is not None:  # (fork) 只读
            await _finish(self._facet_check_task)
        if self._scan_alert_task is not None:
            await _finish(self._scan_alert_task)
        if self._outputs_fill_task is not None:  # (fork)
            await _finish(self._outputs_fill_task)
        if self.runtime.watcher_service is not None:
            await self.runtime.watcher_service.stop()
        await self._feed_service.stop()
        await _finish(self._feed_task)
        await self._cron_scheduler.stop()
        await _finish(self._cron_task)
        await self.runtime.stop_workers()
        if self.runtime.sessions is not None:
            self.runtime.sessions.flush()  # 去抖期内尚未写出的会话 cookie: 紧跟在 stop_workers 之后, 不被后面的关闭步骤出错拖累
        self.runtime.resource_store.flush_placeholder_memory()  # (fork) 去抖期内尚未写出的上游占位图记录
        # stop_workers 限时等进行中的任务, 其间结束的整理可能刚安排过清理: 要在它之后取消, 且先于关数据库引擎.
        await cancel_background_sweeps()
        if self.runtime.playback_factory is not None:
            await self.runtime.playback_factory.aclose()
        if self.runtime.browser is not None:
            await self.runtime.browser.close()
        await close_node_line(self.runtime.exit_health)  # (fork)
        await self.runtime.web_client.close()
        if self.runtime.translation_cache is not None:
            await self.runtime.translation_cache.close()
        if self.runtime.ruling_store is not None:
            await self.runtime.ruling_store.close()
        if self.runtime.sources_store is not None:
            if sources_runtime.get_store() is self.runtime.sources_store:
                sources_runtime.set_store(None)
            await self.runtime.sources_store.close()
        if self.runtime.raw_page_store is not None:
            await self.runtime.raw_page_store.close()
        if self.runtime.lineage_store is not None:
            if lineage_runtime.get_store() is self.runtime.lineage_store:
                lineage_runtime.set_store(None)
            await self.runtime.lineage_store.close()
        if self.runtime.semantic is not None:
            self.runtime.semantic.close()
        embeddings = self.runtime.embeddings
        if embeddings is not None:
            await embeddings.close()
        await cancel_scan_alert_rebuilds()
        with suppress(Exception):  # (fork) 任务号记号文件; 写不进不挡关停
            await self.runtime.repo.save_task_id_floor()
        await self._engine.dispose()
        set_archive_dir(None)
        set_journal(ChangeJournal(None))
        outputs_store = get_outputs()
        if outputs_store.enabled:
            set_outputs(OutputsStore(None))
            outputs_store.close()
        if self._instance_lock is not None:  # (fork) 最后才放
            self._instance_lock.release()
        logger.info("amane service stopped")


async def _backfill_reparsed_raw(repo: Repository) -> None:
    """(fork) 现行的重新解析快照补进主库一次 (``sources/reparse_sync.py``)."""
    sources, lineage = sources_runtime.get_store(), lineage_runtime.get_store()
    if sources is None or lineage is None:
        return
    try:
        if changed := await sync_all_reparsed(repo, sources, lineage):
            logger.info("reparsed snapshots backfilled into library", films=changed)
    except Exception as exc:
        logger.warning("reparsed snapshot backfill failed", exc_info=True)
        failures.note("startup:reparsed_backfill", "重新解析的结果没补进库", exc, threshold=1, hint=failures.NEXT_START)


async def _check_facet_links(repo: Repository) -> None:
    """(fork) 启动时只读核对名单 / 标签文字与关联行, 对不上只记 WARNING (不改)."""
    try:
        found = await repo.check_facet_links()
        if found:
            logger.warning(
                "facet links disagree with film fields",
                films=len({item.metadata_id for item in found}),
                by_kind=dict(Counter(str(item.kind) for item in found)),
                numbers=sorted({item.number for item in found})[:20],
            )
    except Exception:
        logger.warning("facet link check failed", exc_info=True)


async def _rebuild_scan_alerts(repo: Repository, alerts: AlertBoard) -> None:
    # 与删库、改库触发的重算共用同一个单飞任务, 不并行写告警栏.
    await request_scan_alert_rebuild(repo, alerts)


async def start_app(
    config: ConfigManager | None = None, *, on_serving: Callable[[AppRuntime], None] | None = None
) -> AppSession:
    """按约定顺序组装并启动完整进程, 返回可 ``aclose`` 的会话.

    (fork, Q605) ``on_serving`` 在运行时对象建好、启动补做开始之前调用一次.
    """
    # (fork) 单实例锁要在动数据目录 (含设置文件)、起 worker、跑启动补算之前
    cold = config.cold if config is not None else ColdSettings()
    ensure_outside_source_checkout(cold.data_dir)  # 取锁会建数据目录, 先挡掉源码目录里的
    try:
        lock = acquire_instance_lock(cold.data_dir)
    except DataDirInUse as exc:
        # 日志文件是另一个实例在写, 这里只往控制台说
        logger.error("data directory already in use, exiting", data_dir=str(cold.data_dir.resolve()))
        startup_error.report(str(exc))
        raise
    serving = False

    def now_serving(runtime: AppRuntime) -> None:
        nonlocal serving
        serving = True
        if on_serving is not None:
            on_serving(runtime)

    try:
        config = config if config is not None else ConfigManager.with_cold(cold)
        session = await _start_app(config, on_serving=None if on_serving is None else now_serving)
    except BaseException:
        if not serving:  # 已经在接请求的, 运行时还活着, 锁留到进程退出
            lock.release()
        raise
    session._instance_lock = lock
    return session


async def _start_app(config: ConfigManager, *, on_serving: Callable[[AppRuntime], None] | None) -> AppSession:
    reset_sweep_throttle()  # 同一进程内重启: 清掉上一轮的「正在关闭」标志与节流记录
    # (fork) 弃置压缩包的钥匙表: 当前与历史密码各补一把钥匙 (可重复跑)
    config.ensure_discard_keys()
    cold = config.cold
    hot = config.hot

    # 事件总线须先于日志, 以便日志转发到 WS
    event_bus = EventBus()
    setup_logging(
        hot.logging.level,
        event_bus=event_bus,
        log_dir=cold.log_dir,
        max_mb=cold.log_max_mb,
        backups=cold.log_backups,
        keep_days=lambda: config.hot.logging.app_log_keep_days,
    )
    enable_log_queue()  # (fork) 写日志文件与控制台放单独线程, 磁盘忙时不停住事件循环

    logger.info("starting amane service", data_dir=str(cold.data_dir), code_version=code_version())
    log_inventory(cold.log_dir)  # (fork) Q489: 现有日志文件记一次

    # (fork) 上一次启动的时刻: 启动补做写账号的任务只认那之后失败的
    this_boot = datetime.now(UTC)
    previous_boot = await asyncio.to_thread(swap_start_stamp, cold.data_dir, this_boot)
    if swept := await asyncio.to_thread(sweep_stale_tmp, cold.data_dir):  # (fork) 上次崩溃留下的临时文件
        logger.info("stale temp files removed", count=swept)

    # 测试模式账本: 随进程一份, 路径固定在数据目录下; 开关随热配置 (启动与每次 rebuild 同步).
    journal = ChangeJournal(journal_path_for(cold.data_dir))
    journal.task_id_source = get_task_id
    journal.set_active(hot.test_mode.enabled)
    set_journal(journal)
    op_intents.configure(cold.data_dir / "op_intents")  # (fork)
    configure_side_trash(cold.data_dir / "side_trash.txt")  # (fork)
    backup_cleanup = register_backup_cleanup(config)  # (fork) 要在建库之前: 迁移前备份做完就按保留规则清理
    # 成果清单 (第三层): 一直在记 (测试模式开或关都记), 独立 SQLite, 只追加, 不经 Alembic; 首次有东西要记才建文件.
    outputs_store = OutputsStore(cold.data_dir / OUTPUTS_DB_NAME)
    outputs_store.task_id_source = get_task_id
    outputs_store.number_source = film_number_reader(cold.db_path)  # (fork)
    set_outputs(outputs_store)
    if hot.test_mode.enabled:
        logger.warning("test mode enabled: library changes are journaled and originals are preserved")

    # 被覆盖 / 被移除前的快照与字段改动记录 (追加 jsonl), 在数据目录下.
    set_archive_dir(cold.data_dir / ARCHIVE_DIRNAME)
    connection_log().bind(cold.data_dir)  # 登录与连接状态页的观察记录 (读回上次的)

    plugin_manager = PluginManager.discover(cold.data_dir)
    for failure in plugin_manager.failures:
        logger.warning(
            "source plugin unavailable",
            plugin=failure.name,
            path=failure.value,
            error=failure.error,
        )
    plugin_manager.validate_hot_settings(hot, require_available=False)

    db_log_policy = DbLogPolicy()
    engine = await create_async_engine_from_path(
        cold.db_path,
        policy=db_log_policy,
        pool=pool_limits(hot.worker.concurrency, hot.worker.effective_max_parked),  # (fork)
    )
    # 向量 sidecar, 不纳入 Alembic; 删除该文件即清空索引. 惰性建立连接, 未使用语义检索时不创建文件.
    embeddings = EmbeddingStore(cold.data_dir / "embeddings.db")
    write_lock = asyncio.Lock()
    repo = Repository(engine, embeddings=embeddings, write_lock=write_lock, rating_config=lambda: config.hot.rating)
    bind_hot_readers(repo, config)  # (fork) 早于排规则重跑与起 worker

    # 会话级只读引擎, 不纳入 Alembic; dsn 变更经 _rebuild() 重建
    r18_db = build_r18_db(hot.r18)
    if r18_db is not None:
        logger.info("r18 read engine ready", db=hot.r18.db_name)

    # 网络层: 限速器 → HTTP 客户端 → 爬虫工厂
    alerts = AlertBoard()
    broadcast_changes(alerts, event_bus)
    failures.bind(alerts)  # (fork) 出错往告警栏说
    await repo.import_legacy_orphan_archives()  # (fork) 上一版空条目清理的留档转成修改记录
    try:  # (fork) 撤销留档坏了的先标出来; 读写数据库出错不挡启动
        with failures.startup("undo_records", "启动时撤销留档没检查成"):
            await repo.check_undo_records()
    except Exception:
        logger.warning("undo record check failed", exc_info=True)
    release_retry.configure(cold.data_dir)  # (fork) 上次没排上的补排整理
    data_usage_scans: dict[
        tuple[bool, DataUsagePart | None], SharedScan
    ] = {}  # (fork) 进行中的占用扫描; 备份清理删完后丢掉
    watch_backup_cleanup(backup_cleanup, alerts, data_usage_scans.clear)  # (fork)
    task_log_usage = TaskLogUsageCache()  # (fork) 数据管理页记住的任务日志大小; 日志保留清理删后丢掉
    sessions = SessionStore(
        persist=make_cookie_persister(config),
        on_login_state=login_state_listener(alerts),
        on_suspension=suspension_listener(alerts),
        state_path=cold.data_dir / STATE_FILE,
    )
    exit_health = ExitHealth()  # (fork) 代理池出口的冷却记录: 会话级, AppRuntime 持有并在热重载时传回
    attach_node_line(  # (fork) Surfshark 节点: 会话级, 用到时才连接
        exit_health,
        NodeLine(
            cold.data_dir / "surfshark" / "run",
            node_catalog(exit_health, cold.data_dir),
            lambda: ensure_mihomo(cold.data_dir, config.hot.network.proxy),
            on_problem=node_problem_listener(alerts),
        ),
    )
    set_alert_sink(alerts)  # 刮削处理器的告警 (按需站退回主路由) 也进告警栏
    # 设置里用到的浏览器引擎包没装 (如开发环境被不带参数的 uv sync 删掉 browser extra): 只告警, 不拦启动.
    refresh_dependency_alerts(hot, alerts)
    stack = build_network_stack(
        hot,
        r18_db=r18_db,
        data_dir=cold.data_dir,
        plugin_manager=plugin_manager,
        sessions=sessions,
        exit_health=exit_health,  # (fork) 代理池
        repo=repo,  # (fork) minnano 兜底来源复用已抓过的演员页
        on_corner_pending=corner_pending_listener(alerts),  # (fork) 角落小窗等确认开窗 -> 告警栏横幅
    )
    sessions.announce_suspensions()  # 重启前还没解除的账号停用: 告警栏照常显示, 到期前仍不请求
    web_client = stack.web_client
    http_client = stack.http_client
    factory = stack.factory

    resource_store = ResourceStore(engine=engine, base_dir=cold.data_dir / "resources", write_lock=write_lock)

    # 独立 SQLite, 不纳入 Alembic; 删除文件即清空. 惰性建连.
    translation_cache = TranslationCache(cold.data_dir / "translations.db")
    # 同一文本的并发翻译合并为一个请求; 与缓存同属会话级, 热重载时复用.
    translation_coalescer = TranslationCoalescer()
    # 大模型裁决答复的留存: 独立 SQLite, 不经 Alembic, 数据管理页归「其他数据」不可清. 惰性建连.
    ruling_store = RulingStore(cold.data_dir / "llm_rulings.db")
    # 详情页原文库 (第一层): 独立 SQLite, 不经 Alembic, 数据管理页归「受保护」, 导出与备份不带. 惰性建连.
    raw_page_store = RawPageStore(cold.data_dir / RAW_PAGES_DB_NAME)
    # 来源库 (第一层: 站点快照观测、页面观测、失败尝试): 独立 SQLite, 只追加, 不经 Alembic, 数据管理页归「受保护」. 惰性建连.
    sources_store = SourcesStore(cold.data_dir / SOURCES_DB_NAME, raw_page_store)
    sources_runtime.set_store(sources_store)

    async def _test_mode_active() -> bool:
        skip, _ledger_open = await sweep_test_mode_state(config.hot)
        return skip

    # 来源库保留期清理: 先打回收包再删, 第二层在用的不清, 测试模式不清; 回收包到期与自动清理由 TrashJanitor 调度.
    sources_purger = SourcesPurger(
        sources_store,
        raw_page_store,
        lineage_path=cold.data_dir / LINEAGE_DB_NAME,
        archive_dir=cold.data_dir / ARCHIVE_DIRNAME,
        test_mode_active=_test_mode_active,
    )
    # 第二层 (字段来源、身份判定记录): 独立 SQLite, 只追加, 不经 Alembic, 数据管理页归「受保护」. 惰性建连.
    lineage_store = LineageStore(cold.data_dir / LINEAGE_DB_NAME)
    lineage_runtime.set_store(lineage_store)

    # 会话级 ResultCache; rebuild 只换工厂, 不清除缓存
    agent_service = AgentService(
        db_path=cold.db_path,
        data_dir=cold.data_dir,
        repo=repo,
        cache=ResultCache(ttl_s=hot.agent.result_cache_ttl_s, max_entries=hot.agent.result_cache_max_entries),
        config=hot.agent,
    )

    # 信任边界: 安全目录 + API token
    libraries_at_start = await repo.list_libraries()
    outputs_store.register_libraries(
        [(root, lib.id) for lib in libraries_at_start if lib.id is not None for root in lib.roots]
    )
    safe_dirs = build_safe_dirs(cold, repo_watch_paths=[root for lib in libraries_at_start for root in lib.roots])
    if safe_dirs is None:
        logger.info("safe dirs unrestricted", sentinel=SAFE_DIRS_ALLOW_ALL)
    else:
        logger.info("safe dirs for file browser", dirs=[str(d) for d in safe_dirs])
    api_token = resolve_api_token(cold.token, cold.data_dir)
    # 校验关闭时资源端点免鉴权, 图片 token 无意义.
    image_token = resolve_image_token(cold.image_token, cold.data_dir) if api_token is not None else None
    # 日志不记 token 原值 (app.log 会被归档, Q116): 只记来源、文件路径与 sha256 前 8 位指纹.
    if api_token is not None:
        logger.info(
            "api token auth enabled", **_token_log_fields(cold.token, cold.data_dir / API_TOKEN_FILE, api_token)
        )
    log_access_policy(hot.access.allowed_networks, token_enabled=api_token is not None)  # (fork) 允许访问的网段
    if image_token is not None:
        logger.info(
            "image token auth enabled",
            **_token_log_fields(cold.image_token, cold.data_dir / IMAGE_TOKEN_FILE, image_token),
        )

    library_locks = LibraryTaskLocks()
    inventory_store = InventoryStore()
    legacy_cleanup_store = LegacyCleanupStore()
    semantic_service = SemanticService(repo, resource_store, cold.data_dir, hot.semantic)
    hot_source = LiveHotSource(
        config,
        translation_cache=translation_cache,
        translation_coalescer=translation_coalescer,
        web_client=web_client,
        ruling_store=ruling_store,  # (fork)
    )
    forum_hub = ForumHub(cold.data_dir, alerts=alerts)  # (fork)
    surfshark_nodes = node_catalog(exit_health, cold.data_dir)  # (fork)
    cloud115_hub = ConnectionHub(lambda: config.hot, cold.data_dir, repo=repo, catalog=surfshark_nodes)  # (fork)
    cloud115_jobs = JobService(  # (fork)
        repo, lambda: config.hot, cold.data_dir, cloud115_hub, companion_targets=companion_targets, alerts=alerts
    )
    transcode = TranscodeService(repo, lambda: config.hot, cold.data_dir, alerts=alerts)  # (fork)
    sound = SoundService(repo, lambda: config.hot, cold.data_dir)  # (fork) 合集识别的声纹
    cloud115_repack = RepackService(  # (fork)
        repo, lambda: config.hot, cold.data_dir, alerts=alerts, hub=cloud115_hub, intake=transcode.intake
    )
    llm_service = LocalServiceManager(config, repo)
    dependencies = build_dependency_service(  # (fork)
        lambda: config.hot,
        cold.data_dir,
        cold.log_dir,
        llm_service=llm_service,
        hub=cloud115_hub,
        catalog=surfshark_nodes,
        transcoding=lambda: transcode.busy or sound.busy,
    )
    handlers = build_handlers(
        repo,
        factory,
        web_client,
        resource_store,
        hot,
        safe_dirs,
        translation_cache,
        translation_coalescer,
        cold.data_dir,
        plugin_manager,
        library_locks=library_locks,
        inventory_store=inventory_store,
        legacy_cleanup_store=legacy_cleanup_store,
        semantic=semantic_service,
        hot_source=hot_source,
        ruling_store=ruling_store,
        sources_store=sources_store,
        raw_page_store=raw_page_store,
        forum=forum_hub,
        recompute_worker=worker_main,  # (fork) 离线重算的多进程分片
        cloud115_repack=cloud115_repack,  # (fork)
        rehold_data_pack=data_pack_rehold(config),  # (fork)
    )

    facet_rule_rerun = FacetRuleRerun(
        repo, lambda: lineage_store, get_sources=lambda: sources_store, get_hot=lambda: config.hot
    )  # (fork) 规则登记的自动重跑
    post_batch_dedup = PostBatchDedup(repo, lambda: config.hot, facet_rule_rerun.underway)  # (fork)
    outputs_stale_auto = OutputsStaleAuto(repo, facet_rule_rerun.underway)  # (fork) 自动重跑做完后的 NFO 过期检查
    worker = AsyncWorker(
        repo=repo,
        handlers=handlers,
        concurrency=hot.worker.concurrency,
        poll_interval=hot.worker.poll_interval,
        start_interval=hot.worker.start_interval,
        shutdown_timeout=hot.worker.shutdown_timeout,
        event_bus=event_bus,
        log_dir=cold.log_dir,
        get_hot=lambda: config.hot,
        max_parked=hot.worker.effective_max_parked,  # (fork) 工作位软让位
        on_groups_settled=settled_hooks(
            ("规则重跑", facet_rule_rerun.on_groups),
            ("自动查重", post_batch_dedup.on_groups),
            ("NFO 过期检查", outputs_stale_auto.on_groups),
            ("空条目清理", request_on_groups),
        ),  # (fork) 规则重跑往下走 (先于批量查重: 它刚排上的同类查重就不再排)、批量刮削后自动查重、过期检查
        on_groups_closing=post_batch_dedup.defer,  # (fork) 关闭时不再排任务, 只记下待查重的分组
        extra_held_types=translation_gate().held_task_types,  # (fork) 翻译后端在等条件时纯翻译任务留队
        unavailable_sites=lambda: unavailable_sites_of(
            sessions, stack.browser, exit_health
        ),  # (fork) 与重建 worker 时同一个构造
    )
    feed_service = FeedService(repo, web_client)

    # (fork, Q501 / Q505) 界面会话与无人模式: 启动时从库里载入
    access = AccessGeneration(repo, cold.data_dir)
    ui_sessions = UiSessionService(repo, lambda: config.hot.access, cold.data_dir, generation=access)
    unattended = UnattendedService(repo, event_bus, access)
    ui_sessions.retract = partial(retract_after_reuse, ui_sessions, unattended, config)
    await load_access(access, ui_sessions, unattended)

    playback_state = PlaybackState()
    runtime = AppRuntime(
        ui_sessions=ui_sessions,  # (fork)
        unattended=unattended,  # (fork)
        data_usage_scans=data_usage_scans,  # (fork)
        task_log_usage=task_log_usage,  # (fork)
        repo=repo,
        config=config,
        worker=worker,
        web_client=web_client,
        http_client=http_client,
        factory=factory,
        event_bus=event_bus,
        release_checker=ReleaseChecker(),
        resource_store=resource_store,
        proxy_failure_cache=ProxyFailureCache(),
        feed_service=feed_service,
        safe_dirs=safe_dirs,
        api_token=api_token,
        image_token=image_token,
        translation_cache=translation_cache,
        translation_coalescer=translation_coalescer,
        ruling_store=ruling_store,
        raw_page_store=raw_page_store,
        sources_store=sources_store,
        sources_purger=sources_purger,
        lineage_store=lineage_store,
        hot_source=hot_source,
        r18_db=r18_db,
        agent_service=agent_service,
        plugin_manager=plugin_manager,
        playback_state=playback_state,
        library_locks=library_locks,
        inventory_store=inventory_store,
        legacy_cleanup_store=legacy_cleanup_store,
        semantic=semantic_service,
        playback_factory=PlaybackFactory(
            plugin_manager=plugin_manager,
            plugin_configs=hot.plugins,
            http_client=http_client,
            web_client=web_client,
            data_dir=cold.data_dir,
            proxy=hot.network.proxy,
            state=playback_state,
        ),
        browser=stack.browser,
        sessions=sessions,
        exit_health=exit_health,  # (fork) 代理池
        alerts=alerts,
        forum=forum_hub,
        recompute_worker=worker_main,  # (fork) 离线重算的多进程分片
        cloud115_repack=cloud115_repack,  # (fork)
        cloud115_jobs=cloud115_jobs,  # (fork)
        transcode=transcode,  # (fork)
        sound=sound,  # (fork)
        dependencies=dependencies,  # (fork)
        started_at=facet_rule_rerun.started_at,  # (fork)
        llm_service=llm_service,
    )
    live: list[AppRuntime] = []
    live.append(runtime)  # (fork)
    # (fork, Q605) 到这里接口要用的东西都建好了: 可以开始接请求 (写请求仍等补做完, api/startup_gate.py).
    # 下面的启动补做顺序不变.
    if on_serving is not None:
        on_serving(runtime)
        await asyncio.sleep(0)

    # 上次若被强杀 (开发版重启脚本), 会留下永远 RUNNING 的行; 须在 worker 认领前清扫.
    # 先放回被中断的整理任务, 再对账整理意图 (被打断在「文件已挪、路径未提交」的补提交路径并补排整理):
    # 补排经 enqueue_organize 去重: 只有带 media_file_ids、选项相同的排队整理算覆盖; 放回的原任务按目录 / 整库时
    # 仍会另建, 同一部片可能被先后整理两次 (重复写一次 NFO, 无害).
    steps = StartupSteps(alerts)  # (fork) 启动步骤出错不挡启动: 暂停自动任务并告警
    await steps.run(  # (fork) 任务号只增不复用; 须在任何任务新建之前
        "task_id_floor", "任务号起点没对齐", partial(repo.seed_task_id_floor, cold.data_dir, cold.log_dir), None
    )

    async def _recover_tasks() -> None:
        if worker_running():  # 「再试一次」: 有任务在跑时不能把它们当残留清掉
            raise RuntimeError("有任务正在跑, 请重启程序")
        await schedule_tmp_cleanup(repo)  # (fork) 须在清扫 RUNNING 之前记下涉及的目录
        swept: list[tuple[int, bool]] = []  # (fork, Q491)
        requeued, failed = await repo.recover_interrupted_tasks(
            REQUEUE_ON_SHUTDOWN,
            swept=swept,
            count_types=RESTART_COUNTED,
            max_interrupts=MAX_INTERRUPTS,
            grace_seconds=INTERRUPT_GRACE_SECONDS,
        )
        if requeued or failed:
            logger.warning("interrupted tasks from previous run", requeued=requeued, marked_failed=failed)
        await asyncio.to_thread(note_interrupted, cold.log_dir, swept, "上次运行异常退出, 任务被中断")  # (fork, Q491)
        await alert_interrupted(repo)  # (fork) 不自动续做的任务进告警栏

    def worker_running() -> bool:  # 改过设置后执行器会换新的, 要看现在的 (含退役中的)
        return any(r.running_task_count for r in live)

    async def _reconcile_organize() -> None:
        committed, cleared, kept = await reconcile_organize_intents(repo, safe_dirs, cold.data_dir)
        if committed or cleared or kept:
            logger.warning("organize intents reconciled", committed=committed, cleared=cleared, kept=kept)

    await steps.run("interrupted_tasks", "启动时上次被中断的任务没收拾成", _recover_tasks, None)
    try:  # (fork) 强杀留下的半成品备份: 只提示
        with failures.startup("partial_backups", "启动时没能查没写完的备份"):
            report_partial_backups(cold.data_dir)
    except Exception:
        logger.warning("partial backup check failed", exc_info=True)
    # (fork, R-94) 升级前排着的 115 整理任务没记用户看过的清单: 取消并告警; 须在放回中断任务之后、worker 启动之前
    await steps.run(
        "cloud115_stale_apply", "升级前排着的 115 整理任务没取消成", partial(cancel_unreviewed_applies, repo, alerts), 0
    )
    await steps.run("organize_intents", "启动时整理中断对账没做成", _reconcile_organize, None)

    async def _release_want_writing() -> None:
        # (fork, Q541) 被强杀时写到一半的「我想要」按写入意图退回待办; 不等下一个同步任务 (没有别的片到期就永远不排)
        if worker_running():  # 「再试一次」: 正在写的行不能当残留退回
            raise RuntimeError("有任务正在跑, 请重启程序")
        released = await repo.download_jl_reset_writing(datetime.now(UTC))
        if released:
            logger.warning("javlibrary want left in writing released", count=released)

    await steps.run("want_writing", "启动时没能恢复写到一半的「我想要」", _release_want_writing, None)
    # (fork) 上次被强杀的查重回收 / 删除 / 弃置 / 撤销弃置: 收尾或退回, 结果挂到界面告警
    recovered = await recover_interrupted_ops(repo)
    raise_recovery_alert(alerts, recovered, offline=offline_count())
    # (fork) 弃置片在数据目录里的文件对账 (存量迁移进 discarded/, 重复跑无副作用); 失败不拦启动
    try:
        with failures.startup("discard_cache_migrate", "启动时弃置片缓存文件迁移没做成"):
            moved = await migrate_discarded_resources(repo, resource_store)
    except Exception:
        logger.warning("discarded resources migration failed", exc_info=True)
    else:
        if moved.moved or moved.restored or moved.failed:
            logger.warning(
                "discarded resources migrated",
                films=moved.films,
                moved=moved.moved,
                restored=moved.restored,
                shared=moved.shared,
                failed=moved.failed,
            )
    # (fork) 导出 / 导入钥匙时被强杀的进程, 会把明文钥匙留在系统临时目录
    try:
        with failures.startup("key_leftovers", "含明文钥匙的临时目录清理没做成"):
            if leftovers := await asyncio.to_thread(sweep_leftovers, pid_alive):
                logger.warning("discard key export leftovers removed", count=leftovers)
    except Exception:
        logger.warning("discard key export leftovers cleanup failed", exc_info=True)
    # (fork) 上次删除弃置片数据没清完的部分补做; 旧弃置记录里只有密码指纹的, 补上钥匙编号
    try:
        with failures.startup("discard_pending", "启动时弃置数据的待删步骤没做完"):
            await backfill_discard_key_ids(repo, config.hot.discard)
            await repo.sync_discard_packs()  # (fork) 存量弃置记录补进包登记 (可重复跑), 须在补做删除之前
            pending = await finish_pending_deletes(repo, resource_store, DeleteStores(lineage_store, sources_store))
            if pending.lineage_error or pending.sources_error or pending.resource_failures:
                logger.warning("pending discarded data cleanup still incomplete", sources_error=pending.sources_error)
    except Exception:
        logger.warning("pending discarded data cleanup failed", exc_info=True)
    # (fork, Q499) 来源库里没记归属的影片快照按番号补一次归属; 须在上面的待删步骤之后、worker 启动之前
    try:
        with failures.startup("snapshot_owner", "来源库快照的归属没补上"):
            await fill_snapshot_owners(repo, sources_store, lineage_store)
    except Exception:
        logger.warning("snapshot owner fill failed", exc_info=True)
    for warning in await asyncio.to_thread(rar_warnings, config.hot.discard):  # (fork)
        logger.warning("discard tool check", warning=warning)
    reopened_images = await steps.run(
        "image_reviews", "启动时处理到一半的图片审核没退回", repo.recover_processing_image_reviews, 0
    )
    if reopened_images:
        logger.warning("image reviews left processing reopened", count=reopened_images)

    # 评分是派生列: 升级迁移只回填旧口径, 这里按当前配置重算一次; 须先于 worker, 避免与抓取写入交错.
    try:
        with failures.startup("ratings", "启动时评分重算没做成"):
            rating_changed = await repo.recompute_ratings(hot.rating)
    except Exception:
        logger.warning("rating recompute failed", exc_info=True)
    else:
        logger.info("ratings recomputed", changed=rating_changed)

    # (fork) 脚本写进的手工映射一次性核对; 须先于自动重跑. 出错不拦启动, 下次启动再试
    try:
        with failures.startup("genre_manual_audit", "启动时手工分类映射核对没做成"):
            await settle_manual_genre_mappings(repo, tag_target(hot))
    except Exception:
        logger.warning("manual genre mapping audit failed", exc_info=True)

    # (fork) 系列门槛: 补算存量系列的激活状态; 须先于 worker
    await steps.run("series_activation", "启动时系列激活状态没补算成", partial(backfill_series_state, repo), None)
    # (Q114) 12-19 前批量写进去的填字判定撤销 (清单 A-32); 只标取代, 不排重新还原
    await steps.run("unmask_bulk_fill", "启动时批量填字判定没撤销成", repo.revoke_bulk_fill_decisions, 0)

    # 片长不符的审核是派生记录: 配置在关机期间改过 (手改 TOML) 时, 按当前容差对一遍.
    try:
        with failures.startup("durations", "启动时片长核对没做成, 该进待审的可能没进"):
            duration_summary = await check_durations(repo, hot.video_info)
    except Exception:
        logger.warning("duration recheck failed", exc_info=True)
    else:
        logger.info("durations rechecked", changed=duration_summary.changed)
    try:  # (fork) 撤了待审而还没整理的存量: 只提示
        waiting = await restore_held_organize(repo)
    except Exception as exc:
        logger.warning("held organize restore failed", exc_info=True)
        failures.note("restore_held_organize", "启动时查待整理文件没做成", exc, threshold=1, hint=failures.NEXT_START)
    else:
        if waiting:
            logger.info("files passed review, organize left to user", files=waiting)

    repo.set_group_notifier(worker.notify_groups)
    if paused := pause_state.load(cold.data_dir):  # (fork) 重启前按下的暂停还在
        worker.set_paused(True)
        logger.warning("worker stays paused across restart", paused_by=paused.by, paused_at=paused.at.isoformat())
    resume_pending = False
    resume_scope: frozenset[int] = frozenset()
    policy = hot.worker.resume_on_start
    unfinished = None
    if policy != "continue":
        try:  # (fork) 读不出上次没做完的任务: 照常启动, 自动任务先暂停, 由用户决定
            with failures.startup("unfinished_tasks", "启动时上次没做完的任务没读出来, 自动任务已暂停"):
                resume_scope = await snapshot_unfinished(repo)
                unfinished = await summarize_unfinished(repo, resume_scope, hot.worker.held_types)
        except Exception:
            logger.warning("unfinished task snapshot failed", exc_info=True)
            worker.set_paused(True)
        if unfinished is not None and unfinished.total:
            if policy == "restart":
                try:
                    await restart_unfinished(repo, resume_scope)
                except Exception as exc:
                    # 重新开始出错不能让程序起不来: 退回询问, 旧任务原样留在队列里等用户决定.
                    logger.error("resume restart failed, falling back to ask", exc_info=True)
                    failures.note(  # (fork)
                        "startup:resume_restart",
                        "上次没做完的任务没能重新开始",
                        exc,
                        threshold=1,
                        hint="旧任务还在队列里, 请到任务页决定继续还是重新开始",
                    )
                    policy = "ask"
            if policy == "ask":
                # 决定之前不认领: 暂停是 worker 自带的, 手动 "恢复" 等同「继续」(见 resume_task_worker).
                worker.set_paused(True)
                resume_pending = True
                logger.warning("unfinished tasks wait for decision", **unfinished.model_dump(exclude={"root_task_ids"}))
    try:  # (fork) 以前因连接池超时 / 数据库被锁直接记了失败的任务, 放回队列补做一次 (须在上面的恢复询问之后, 不算「上次没做完」)
        with failures.startup("revive_transient", "启动时以前因一时故障失败的任务没能放回队列"):
            if revived := await revive_transient_failed(
                repo, REQUEUE_ON_SHUTDOWN, config.hot, previous_boot, this_boot
            ):
                logger.info("tasks failed on temporary resource shortage requeued", count=revived)
    except Exception:
        logger.warning("requeue of transient failures failed", exc_info=True)
    # (fork) 放回时去掉过整理的, 告诉用户哪些还要自己整理
    await steps.run("organize_dropped", "启动时没整理的改名没列出来", partial(alert_organize_dropped, repo), None)
    # (fork) 交互任务提档: 排队中的存量按设置校正
    await steps.run("priorities", "启动时任务优先级没对齐", partial(align_queued_priorities, repo, hot), None)
    await align_site_backfill_priority(repo)  # (fork) 旧版本排的新站补抓降到更低档; 自己兜错, 不挡启动
    await requeue_unsent_failures(repo, hot)  # (fork) 旧版本把没发请求的站记成了失败: 重排一次; 自己兜错
    await requeue_lost_requests(repo, hot)  # (fork) 来源暂停 / xslist 空页漏掉的请求补排一次; 自己兜错
    await requeue_workless_xslist(repo, hot)  # (fork) 没有作品的演员补排一次 xslist; 自己兜错
    # (fork) 兜底失败行: 想补的字段已被别的站补齐的启动时标成已解决 (在交互任务校正之后、worker 启动之前)
    await steps.run(
        "filled_elsewhere", "启动时已补到的失败记录没清掉", partial(resolve_filled_elsewhere, repo, hot), None
    )
    # (fork) 现行规则下不会再问的共演失败行结案 (须在两个补抓调度器启动之前)
    await steps.run("never_asked", "启动时不会再问的失败记录没清掉", partial(resolve_never_asked, repo, hot), None)
    # (fork) javdb 按需: 队列里不满足条件的补抓任务撤掉
    await steps.run("followups", "启动时过时的补抓任务没撤掉", partial(cancel_unneeded_followups, repo, hot), None)
    await label_legacy_translations(repo, translation_cache)  # (fork) 译文缓存旧行标上刮削来历里记的模型 (只跑一次)
    try:  # (fork) 规则登记还没重跑过的: 影片 → 演员 → 分类依次排上 (不调模型); 上次做完没来得及记的先补记
        with failures.startup("rule_rerun", "规则登记的自动重跑没排上, 库里数据停在旧规则"):
            await facet_rule_rerun.queue()
    except Exception:
        logger.error("rule rerun queue failed", exc_info=True)
    try:  # (fork) Q336: 演员表改动依据的补记, 重启后自动排一次 (做完记在第二层 lineage_repairs)
        with failures.startup("cast_backfill", "演员表改动依据的补记没排上"), as_system_origin():
            await queue_cast_backfill(repo, cold.data_dir / LINEAGE_DB_NAME)
    except Exception:
        logger.warning("cast backfill queue failed", exc_info=True)
    try:  # (fork) 中字判定规则升版: 存量字幕只读重判一次 (平时只有用户扫描媒体库才重判)
        with failures.startup("subtitle_rejudge", "中字判定的存量重判没排上"), as_system_origin():
            await queue_subtitle_rejudge(repo)
    except Exception:
        logger.warning("subtitle rejudge queue failed", exc_info=True)
    if steps.failed:  # (fork) 有步骤没做成: 库里状态可能不对, 自动任务先不跑, 由用户恢复
        worker.set_paused(True)
    worker.start()
    await post_batch_dedup.resume()  # (fork) 重启前因全局还有刮削在跑而推迟的自动查重 (库里有「待查重」标记) 补触发
    try:  # (fork) 自动重跑做完、分组通知没到就重启的: 补排那次 NFO 过期检查
        with failures.startup("stale_check", "NFO 过期检查补排没做成"):
            await outputs_stale_auto.on_groups([])
    except Exception:
        logger.warning("outputs stale check resume failed", exc_info=True)
    # 兜底: 新建演员的入队曾失败 / 被开关挡住时, 没有快照也没排过任务的演员在这里补排 (尊重 auto_scrape).
    try:
        with failures.startup("unscraped_actors", "未刮削演员的补扫没做成"):
            await sweep_unscraped_actors(repo, hot)
    except Exception:
        logger.warning("unscraped actor sweep failed", exc_info=True)
    try:  # 新增 / 新启用的资料站对存量演员补抓一次 (之后的变化由演员站点重排调度每轮检查)
        with (
            failures.startup("actor_backfill", "资料站存量补抓与作品署名回填没排上"),
            as_system_origin(),
        ):  # 启动补抓是系统自动排的: 归当天「系统任务」组, 不进手动零散组
            await sync_new_profile_sites(repo, hot, factory)
            await note_past_first_fetch_failures(repo, sources_runtime.get_store(), hot.actor_scraping.profile_sites)
            await queue_avbase_credit_backfill(repo, hot)  # avbase 旧快照补作品署名 (只一次); 补齐后由最新艺名规则定名
            await queue_avbase_renamed_backfill(repo, hot)  # 改过名、快照还是旧名那一页的重取
    except Exception:
        logger.warning("actor site backfill failed", exc_info=True)
    # 告警栏在进程内, 重启后补算只扫描库的同番号提醒. 候选组要读盘, NAS 离线时会卡住, 所以放后台并限时, 不拖启动.
    scan_alert_task = asyncio.create_task(_rebuild_scan_alerts(repo, alerts))
    reparse_backfill_task = asyncio.create_task(_backfill_reparsed_raw(repo))  # (fork) 只做一次, 后台, 不挡启动
    facet_check_task = asyncio.create_task(_check_facet_links(repo))  # (fork) 每次启动只读核对一遍, 后台, 不挡启动

    cron_scheduler = CronScheduler(repo, r18=lambda: config.hot.r18, data_dir=cold.data_dir)  # (fork)
    cron_scheduler.r18_record = lambda: db_import_record(runtime.r18_db)  # (fork) 热重载会换库实例, 每次现取
    cron_task = asyncio.create_task(cron_scheduler.start())

    outputs_fill_task = asyncio.create_task(_fill_output_numbers(outputs_store, cold.db_path))  # (fork)

    feed_task = asyncio.create_task(feed_service.start())

    emitter_task: asyncio.Task[None] | None = None
    if cold.test_log:
        emitter_task = asyncio.create_task(run_random_logging())

    janitor_task = asyncio.create_task(
        TrashJanitor(
            repo,
            config,
            library_locks,
            sources_purger=sources_purger,
            forget_task_logs=task_log_usage.forget,  # (fork)
        ).run_forever()
    )

    performer_flag_task = asyncio.create_task(  # (fork)
        PerformerFlagAutoSync(repo, config, cold.data_dir).run_forever()
    )

    compilation_task = asyncio.create_task(CompilationAuto(repo, config, cold.data_dir).run_forever())  # (fork)
    javlibrary_sync_task = asyncio.create_task(JavlibrarySyncAuto(repo, config).run_forever())  # (fork)
    forum_task = asyncio.create_task(ForumAuto(repo, config, forum_hub).run_forever())  # (fork)
    downloads_task = asyncio.create_task(DownloadsAuto(repo, config).run_forever())  # (fork)
    name_localize_task = asyncio.create_task(NameLocalizeAuto(repo, config).run_forever())  # (fork)
    loop_watch_task = asyncio.create_task(watch_event_loop())  # (fork) 事件循环停住时记下停在哪
    stall.use_limit(lambda: config.hot.worker.library_io_timeout_seconds)  # (fork, Q425)
    library_io_task = asyncio.create_task(watch_library_io(alerts, repo.list_libraries))  # (fork, Q425)
    image_upkeep_task = asyncio.create_task(  # (fork) 图片存量体检与补齐 (后台分批)
        run_image_upkeep(repo, resource_store, web_client, lambda: config.hot, cold.data_dir)
    )
    backup_cleanup_task = asyncio.create_task(
        run_backup_cleanup_daily(
            backup_cleanup,
            partial(run_daily_backup, config, repo, alerts),
            daily_image_upkeep(resource_store, repo, config),
        )
    )  # (fork)

    watcher_service = None
    try:
        watcher_service = WatcherService(
            repo=repo,
            event_bus=event_bus,
            use_polling=hot.watcher.use_polling,
            media_extensions=hot.watcher.media_extensions,
            debounce_seconds=hot.watcher.debounce_seconds,
            observer_timeout=watcher_observer_timeout(hot.watcher),
            video_info=lambda: config.hot.video_info,
            # (fork) 启动后补登记新出现的文件
            manifest_dir=cold.data_dir / "watch_manifest",
        )
        await watcher_service.start()
    except Exception as exc:
        watcher_service = None
        logger.warning("watcher service not started", exc_info=True)
        # (fork)
        failures.note(
            "startup:watcher_service",
            "监视服务没起来, 新放进库的文件不会自动登记",
            exc,
            threshold=1,
            hint=failures.NEXT_START,
        )

    runtime.watcher_service = watcher_service
    runtime.resume_pending = resume_pending
    runtime.resume_scope = resume_scope
    agent_service.bridge.safe_dirs = None if safe_dirs is None else list(safe_dirs)
    agent_service.bridge.watcher = watcher_service
    agent_service.bridge.cancel_running_task = runtime.cancel_task
    agent_service.bridge.nfo_sync_enabled = lambda: config.hot.facet_dedup.sync_nfo  # (fork)
    agent_service.bridge.poll_feed = feed_service.poll_one

    # 启动时清一次到期的预告片本机缓存 (只读库里文件的大小, 后台跑不拖慢启动; 测试模式开着、或关了但账本里
    # 还有可撤回的记录时整个跳过).
    # 登记进后台集合, 与整理触发的清理互斥, 关闭时由 ``cancel_background_sweeps`` 取消.
    schedule_trailer_sweep(resource_store, repo, lambda: hot, startup=True)

    runtime.start_budget_retry()  # 预算用完被跳过的站, 预算恢复后自动补抓 (低优先级、不整理)
    cloud115_jobs.start()  # 与 115 传输: 接着做没做完的
    cloud115_repack.mirror = lambda: runtime.r18_db  # 片库里没有的片拿它的片长核对
    cloud115_repack.start()  # 115 后台重新打包: 关着时只按盘点结果更新待做的清单
    transcode.start()  # 视频转码: 接着做没做完的
    sound.start()  # 声纹: 转好的影片随转随取, 片库现有的在设定的时段补取
    runtime.start_rescue_backoff()  # 兜底失败按退避 (1 / 6 / 24 小时) 自动补抓, 低优先级、不整理
    dependencies.start()  # (fork) 定期检查外部程序有没有新版
    runtime.start_actor_retry()  # 演员站点请求失败 (年龄验证 / Cloudflare / 超时等) 冷却过后定期重排只请求该站的刮削
    runtime.start_translation_guard()  # 翻译连不上 / 模型不存在: 等条件满足再重试, 服务没起由软件起
    runtime.start_connection_checker()  # 每 30 分钟检查一次需要登录的站 (状态页的「上次验证」)
    runtime.start_cooldown_retry()  # 额度冷却结束后自动重裁因额度失败的旧 NFO 审核条目 (启动后先查一次)

    retranslate_task = asyncio.create_task(  # (fork) 翻译失败的自动重译
        AutoRetranslate(repo, lambda: config.hot).run()
    )
    retry_counts = RetryCounts(cold.data_dir / RETRY_COUNTS_FILE)  # (fork) 重试次数重启不清零
    dedup_retry_task = asyncio.create_task(
        AutoDedupRetry(repo, lambda: config.hot, counts=retry_counts).run()
    )  # (fork) 查重待审因模型失败的自动重判
    model_rerun_task = asyncio.create_task(
        AutoModelRerun(repo, lambda: config.hot, lambda: runtime.lineage_store, counts=retry_counts).run()
    )  # (fork) 自动重跑里「要模型」的片, 模型可用时补一次带模型的重算

    async def rekey_then_rejudge() -> None:  # (fork)
        # (Q570) 补键要几分钟, 放后台; 没补完的旧行照旧按送翻译写法认. 重判排的重译在补键之后
        await rekey_translations(repo, translation_cache, config.hot)
        await rejudge_translations(repo, lineage_store, config.hot, facet_rule_rerun.settled)

    rejudge_task = asyncio.create_task(rekey_then_rejudge())  # (fork) 存量译文按译后检查重判一次, 不合格的排队重译
    orphan_sweep_task = asyncio.create_task(  # (fork) 没有影片用的空条目: 有请求时与每天各清一次
        OrphanSweep(
            repo,
            cold.db_path,
            cold.data_dir,
            held_types=lambda: {*config.hot.worker.held_types, *translation_gate().held_task_types()},
            retry_sites=lambda: retrying_sites(config.hot),
        ).run()
    )

    logger.info("amane service ready")
    session = AppSession(
        runtime=runtime,
        _engine=engine,
        _cron_scheduler=cron_scheduler,
        _cron_task=cron_task,
        _feed_service=feed_service,
        _feed_task=feed_task,
        _emitter_task=emitter_task,
        _janitor_task=janitor_task,
        _scan_alert_task=scan_alert_task,
        _reparse_backfill_task=reparse_backfill_task,
        _facet_check_task=facet_check_task,  # (fork)
        _outputs_fill_task=outputs_fill_task,  # (fork)
        _performer_flag_task=performer_flag_task,  # (fork)
        _compilation_task=compilation_task,  # (fork)
        _javlibrary_sync_task=javlibrary_sync_task,  # (fork)
        _forum_task=forum_task,  # (fork)
        _downloads_task=downloads_task,  # (fork)
        _retranslate_task=retranslate_task,  # (fork)
        _dedup_retry_task=dedup_retry_task,  # (fork)
        _model_rerun_task=model_rerun_task,  # (fork)
        _rejudge_task=rejudge_task,  # (fork)
        _orphan_sweep_task=orphan_sweep_task,  # (fork)
        _name_localize_task=name_localize_task,  # (fork)
        _backup_cleanup_task=backup_cleanup_task,  # (fork)
        _loop_watch_task=loop_watch_task,  # (fork)
        _library_io_task=library_io_task,  # (fork, Q425)
        _image_upkeep_task=image_upkeep_task,  # (fork)
    )
    for value in vars(session).values():  # (fork) 各后台任务中途崩掉时进告警栏
        if isinstance(value, asyncio.Task):
            value.add_done_callback(_report_crash)
    return session
