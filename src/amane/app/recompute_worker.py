"""(fork) 离线重算子进程: 组装与服务进程同一套刮削处理器, 只读地算交来的影片 (分发与落表见 ``handlers/recompute_pool.py``).

组装与 ``app/bootstrap.py::start_app`` 同一份配置、同一个 ``build_handlers`` (取其中的 RECOMPUTE 处理器), 区别只在只读:
- 主库不跑迁移、不刷新统计, 主库与 ``lineage.db`` 的连接开 ``query_only`` (沙盒漏拦的写操作在这里直接报错, 该片记 failed, 不会写进库);
- 不清扫中断任务、不启动 worker / 观察器 / 定时任务, 会话与 Cookie 不回写设置;
- 日志按父进程的级别记, 经 ``observability/process_logs.py`` 转回父进程写进 app.log (多个进程直接写同一个 app.log 会在轮转时互相冲突).

允许调模型时子进程照常翻译与裁决 (译文缓存、裁决留存各进程直接写, 都是 WAL), 并发名额用父进程交来的 ``WorkerJob.slots``.
"""

from __future__ import annotations

import asyncio
import os
import traceback
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from ..aggregate import tunables  # (fork)
from ..concurrency.thread_switch import quick_thread_switch
from ..config import ConfigManager, RatingConfig
from ..db import rules_cache
from ..db.engine import BUSY_TIMEOUT_MS
from ..db.models import TaskType
from ..db.repository import Repository
from ..forum.hub import ForumHub
from ..handlers import RecomputeHandler
from ..handlers.models import RecomputePayload
from ..handlers.recompute_pool import PipeEnd, WorkerJob, serve
from ..lineage import runtime as lineage_runtime
from ..lineage.store import LINEAGE_DB_NAME, LineageStore
from ..llm import TranslationCache, TranslationCoalescer
from ..llm.rulings import RulingStore
from ..media import ResourceStore
from ..net.proxy_pool import ExitHealth
from ..net.site_session import STATE_FILE, SessionStore
from ..observability import setup_logging
from ..observability.process_logs import forward_logs
from ..plugins.manager import PluginManager
from ..semantic import SemanticService
from ..sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore
from ..sources import runtime as sources_runtime
from .runtime import LiveHotSource, build_handlers, build_network_stack, build_r18_db

if TYPE_CHECKING:
    from ..db.facet_rules import RulesByKind

__all__ = ["WorkerRuntime", "worker_main", "worker_runtime"]


@dataclass(frozen=True, slots=True)
class WorkerRuntime:
    handler: RecomputeHandler
    repo: Repository
    sources: SourcesStore


def _read_only_engine(db_path: Path) -> AsyncEngine:
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", echo=False)

    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, connection_record):
        cursor = dbapi_conn.cursor()
        cursor.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA query_only=ON")
        cursor.close()

    return engine


@asynccontextmanager
async def worker_runtime(data_dir: Path) -> AsyncGenerator[WorkerRuntime]:
    """按 ``data_dir`` 的设置组装只读的重算处理器. 读到的数据目录与父进程给的不一致时拒绝 (环境变量没传到子进程)."""
    config = ConfigManager.with_cold()
    cold, hot = config.cold, config.hot
    if cold.data_dir.resolve() != data_dir.resolve():
        raise RuntimeError(f"子进程读到的数据目录与父进程不同: {cold.data_dir} != {data_dir}")
    engine = _read_only_engine(cold.db_path)
    write_lock = asyncio.Lock()
    repo = Repository(engine, write_lock=write_lock, rating_config=lambda: config.hot.rating)
    rules_cache.disable(engine)  # (fork) 规则由父进程写, 这里的监听看不到
    repo.set_repost_gap(lambda: config.hot.actor_scraping.repost_gap_days)  # (fork)
    repo.set_period_gap(lambda: config.hot.actor_scraping.name_period_gap_days)  # (fork)
    tunables.bind(lambda: config.hot)  # (fork)
    repo.set_actor_rules(lambda: config.hot.actor_scraping)  # (fork)
    r18_db = build_r18_db(hot.r18)
    plugin_manager = PluginManager.discover(cold.data_dir)
    stack = build_network_stack(
        hot,
        r18_db=r18_db,
        data_dir=cold.data_dir,
        plugin_manager=plugin_manager,
        sessions=SessionStore(state_path=cold.data_dir / STATE_FILE),
        exit_health=ExitHealth(),
        repo=repo,
    )
    resource_store = ResourceStore(engine=engine, base_dir=cold.data_dir / "resources", write_lock=write_lock)
    translation_cache = TranslationCache(cold.data_dir / "translations.db")
    translation_coalescer = TranslationCoalescer()
    ruling_store = RulingStore(cold.data_dir / "llm_rulings.db")
    raw_page_store = RawPageStore(cold.data_dir / RAW_PAGES_DB_NAME)
    sources_store = SourcesStore(cold.data_dir / SOURCES_DB_NAME, raw_page_store)
    lineage_store = LineageStore(cold.data_dir / LINEAGE_DB_NAME, read_only=True)
    sources_runtime.set_store(sources_store)
    lineage_runtime.set_store(lineage_store)
    semantic = SemanticService(repo, resource_store, cold.data_dir, hot.semantic)
    try:
        handlers = build_handlers(
            repo,
            stack.factory,
            stack.web_client,
            resource_store,
            hot,
            None,
            translation_cache,
            translation_coalescer,
            cold.data_dir,
            plugin_manager,
            semantic=semantic,
            hot_source=LiveHotSource(
                config,
                translation_cache=translation_cache,
                translation_coalescer=translation_coalescer,
                web_client=stack.web_client,
                ruling_store=ruling_store,
            ),
            ruling_store=ruling_store,
            sources_store=sources_store,
            raw_page_store=raw_page_store,
            forum=ForumHub(cold.data_dir),
        )
        handler = handlers[TaskType.RECOMPUTE]
        assert isinstance(handler, RecomputeHandler)
        yield WorkerRuntime(handler=handler, repo=repo, sources=sources_store)
    finally:
        sources_runtime.set_store(None)
        lineage_runtime.set_store(None)
        semantic.close()
        await stack.browser.close()
        await stack.web_client.close()
        if r18_db is not None:
            await r18_db.close()
        await translation_cache.close()
        await ruling_store.close()
        await sources_store.close()
        await raw_page_store.close()
        await lineage_store.close()
        await engine.dispose()


async def _serve(conn: PipeEnd, job: WorkerJob) -> None:
    payload = RecomputePayload.model_validate_json(job.payload)
    rating = RatingConfig.model_validate_json(job.rating)
    try:
        async with worker_runtime(Path(job.data_dir)) as runtime:
            conn.send(("ready", os.getpid()))
            gate = asyncio.Semaphore(payload.concurrency)
            rules: dict[int, RulesByKind | None] = {}

            async def compute(batch_no: int, ids: list[int]) -> list[dict[str, object]]:
                if batch_no not in rules:  # 名字规整预演用的规则: 与本进程计算时一样, 一批只读一次
                    rules.clear()
                    rules[batch_no] = await runtime.repo.load_facet_rules()
                return await runtime.handler.compute(
                    ids, payload, runtime.sources, rating, job.run_id, rules[batch_no], gate=gate, slots=job.slots
                )

            await serve(conn, compute)
    except Exception:
        with suppress(OSError):
            conn.send(("error", traceback.format_exc(limit=8)[-2000:]))


def worker_main(conn: PipeEnd, job: WorkerJob) -> None:
    """子进程入口 (spawn 按名字导入): 组装、报告就绪, 然后按父进程交来的影片计算, 直到父进程让它退出或断开."""
    if job.logs is not None:
        forward_logs(job.logs)
    else:
        setup_logging("WARNING")
    quick_thread_switch()
    asyncio.run(_serve(conn, job))
