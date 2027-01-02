"""(fork) 演员表改动依据的补记 (Q336): 把第二层里已有的演员行历史补成 ``cast_changes``; 只写 ``lineage.db``, 主库与备份只读.

步骤: ① 逐片把 ``field_values`` 的演员行历史分批, 相邻两批比名单 (``diff_cast``); ② 刮削路径按当时的记录 (任务结果、重算 detail、
共演记录历史) 与当时有效的快照重建 ``CastSignals``, 交解释器; 别的写入路径按 ``ORIGIN_REASONS`` 给原因; ③ 共演记录历史里状态变了的
补 ``costar_status`` 行, 依据为空的旧条目补一行依据摘要; ④ 导入线程审核清单. 每一页一个事务.

可信度: 原因出自当时的记录 → ``recorded``; 只靠快照推出来的 → ``reconstructed``; 什么都没找到 → ``unknown`` + ``evidence_lost``.

可中断、可重跑: 一批名单已有同锚的 ``cast_changes`` 行就整批跳过 (实时写过的也算), 另有 ``event_key`` 去重; 全部做完才在
``lineage_repairs`` 记 ``cast_changes_backfill_v1``.

读取与计算在 ``cast_backfill_worker``; 读取器 (``lineage/cast_backfill_sources.py``) 的接口见 ``cast_backfill_types``; 解释器、触发、反证经 ``Hooks`` 注入.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Awaitable, Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiosqlite
import structlog

from ..build_info import code_version
from ..db.models import TaskType
from ..handlers.models import CastBackfillSummary, LineageBackfillPayload
from . import append_only as ao
from . import cast_changes as cc
from .cast_backfill_sources import CastBackfillSources
from .cast_backfill_types import BackfillReader
from .cast_backfill_worker import Hooks, Worker, loads
from .cast_review_import import read_review_dir

if TYPE_CHECKING:
    from ..db.repository import Repository

logger = structlog.get_logger()

REPAIR_NAME = "cast_changes_backfill_v1"
REVIEW_DIR_ENV = "AMANE_CAST_REVIEW_DIR"
REVIEW_DIR_NAME = "cast_reviews"

_PAGE = 100
_REPAIRS_DDL = (
    "CREATE TABLE IF NOT EXISTS lineage_repairs ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, applied_at TEXT NOT NULL, rows INTEGER NOT NULL, "
    "code_version TEXT NOT NULL, detail TEXT)"
)

Progress = Callable[[int, int], Awaitable[None]]


def open_reader(data_dir: Path) -> BackfillReader:
    return CastBackfillSources(data_dir)


def default_review_dir(data_dir: Path) -> Path:
    """审核清单目录: 环境变量 ``AMANE_CAST_REVIEW_DIR``, 没设就用数据目录下的 ``cast_reviews``."""
    configured = os.environ.get(REVIEW_DIR_ENV)
    return Path(configured) if configured else data_dir / REVIEW_DIR_NAME


async def backfill_done(lineage_path: Path) -> bool:
    async with aiosqlite.connect(lineage_path, timeout=60) as conn:
        await conn.execute(_REPAIRS_DDL)
        async with conn.execute("SELECT 1 FROM lineage_repairs WHERE name = ? LIMIT 1", (REPAIR_NAME,)) as cur:
            return await cur.fetchone() is not None


async def backfill_needed(lineage_path: Path) -> bool:
    """还没补过、第二层里有演员行: 启动时该排一次."""
    if not lineage_path.is_file() or await backfill_done(lineage_path):
        return False
    async with aiosqlite.connect(lineage_path, timeout=60) as conn:
        async with conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='field_values'") as cur:
            if await cur.fetchone() is None:
                return False
        async with conn.execute("SELECT 1 FROM field_values WHERE field = 'actors' LIMIT 1") as cur:
            return await cur.fetchone() is not None


async def queue_cast_backfill(repo: Repository, lineage_path: Path) -> None:
    """启动时调: 需要补记就排一个只跑 ``cast`` 步的 ``LINEAGE_BACKFILL`` (同类任务在排队或运行时不重复排)."""
    if await backfill_needed(lineage_path):
        await repo.create_task_if_none_active(TaskType.LINEAGE_BACKFILL, LineageBackfillPayload(steps=["cast"]))


class CastBackfill:
    def __init__(
        self,
        data_dir: Path,
        *,
        review_dir: Path | None = None,
        reader_factory: Callable[[Path], BackfillReader] = open_reader,
        hooks: Hooks | None = None,
        page_size: int = _PAGE,
    ) -> None:
        self._data_dir = data_dir
        self._review_dir = review_dir or default_review_dir(data_dir)
        self._reader_factory = reader_factory
        self._hooks = hooks or Hooks()
        self._page = page_size

    async def run(self, lineage_path: Path, progress: Progress | None = None) -> CastBackfillSummary:
        loop = asyncio.get_running_loop()
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cast-backfill")
        worker: Worker | None = None

        def build() -> Worker:
            return Worker(self._data_dir, lineage_path, self._reader_factory(self._data_dir), self._hooks)

        try:
            async with aiosqlite.connect(lineage_path, timeout=60) as conn:
                await cc.ensure_cast_tables(conn)
                await conn.execute(_REPAIRS_DDL)
                await conn.commit()
                built: Worker = await loop.run_in_executor(pool, build)
                worker = built
                summary = CastBackfillSummary()
                await self._films(loop, pool, built, conn, summary, progress)
                await self._costars(loop, pool, built, conn, summary)
                reviews = await self._reviews(loop, pool, built, conn)
                summary.backups_read = [b.name for b in built.reader.backups]
                summary.backups_skipped = [f"{s.path.name}: {s.reason}" for s in built.reader.skipped]
                summary.done = True
                await conn.execute(
                    "INSERT INTO lineage_repairs (name, applied_at, rows, code_version, detail) VALUES (?, ?, ?, ?, ?)",
                    (
                        REPAIR_NAME,
                        ao.now_iso(),
                        summary.rows_written,
                        code_version(),
                        json.dumps({**summary.model_dump(mode="json"), "reviews": reviews}, ensure_ascii=False),
                    ),
                )
                await conn.commit()
                logger.info("cast backfill completed", rows=summary.rows_written, reviews=reviews["imported"])
                # 返回前关掉读取端: 交给 finally 只排队不等, 调用方拿到结果时备份可能还开着.
                # 出错、取消时仍走 finally, 不为等它拖住事件循环
                worker = None
                await loop.run_in_executor(pool, built.close)
                return summary
        finally:
            if worker is not None:
                pool.submit(worker.close)
            pool.shutdown(wait=False)

    async def _write(
        self, conn: aiosqlite.Connection, changes: Sequence[cc.CastChange], summary: CastBackfillSummary
    ) -> None:
        for change in changes:
            outcome = await cc.record_cast_changes(conn, [change], commit=False)
            summary.rows_skipped += outcome.skipped
            if outcome.ids:
                summary.rows_written += 1
                summary.by_certainty[str(change.certainty)] = summary.by_certainty.get(str(change.certainty), 0) + 1
                summary.by_reason[str(change.reason)] = summary.by_reason.get(str(change.reason), 0) + 1
        await conn.commit()

    async def _films(
        self,
        loop: asyncio.AbstractEventLoop,
        pool: ThreadPoolExecutor,
        worker: Worker,
        conn: aiosqlite.Connection,
        summary: CastBackfillSummary,
        progress: Progress | None,
    ) -> None:
        films = await loop.run_in_executor(pool, worker.films)
        for start in range(0, len(films), self._page):
            page = films[start : start + self._page]
            seen: dict[tuple[str, str], set[str]] = {}
            for _mid, number, variant in page:
                async with conn.execute(
                    f"SELECT DISTINCT anchor FROM {cc.CAST_CHANGES} WHERE number = ? AND variant = ? AND track = ?",
                    (number, variant, str(cc.Track.CAST)),
                ) as cur:
                    seen[(number, variant)] = {str(r[0]) for r in await cur.fetchall()}

            def compute(
                page: list[tuple[int, str, str]] = page, seen: dict[tuple[str, str], set[str]] = seen
            ) -> tuple[list[cc.CastChange], int]:
                changes: list[cc.CastChange] = []
                batches = 0
                for mid, number, variant in page:
                    found, count = worker.film_changes(mid, number, variant, seen[(number, variant)])
                    changes += found
                    batches += count
                return changes, batches

            changes, batches = await loop.run_in_executor(pool, compute)
            await self._write(conn, changes, summary)
            summary.batches += batches
            summary.films_scanned += len(page)
            summary.last_metadata_id = page[-1][0]
            if progress is not None:
                await progress(summary.films_scanned, len(films))

    async def _costars(
        self,
        loop: asyncio.AbstractEventLoop,
        pool: ThreadPoolExecutor,
        worker: Worker,
        conn: aiosqlite.Connection,
        summary: CastBackfillSummary,
    ) -> None:
        keys = await loop.run_in_executor(pool, worker.reader.costar_keys)
        for start in range(0, len(keys), self._page):
            page = list(keys[start : start + self._page])
            recorded: dict[tuple[int, str], list[tuple[str | None, str]]] = {}
            for mid, name in page:
                async with conn.execute(
                    f"SELECT costar, occurred_at FROM {cc.CAST_CHANGES} "
                    "WHERE metadata_id = ? AND person = ? AND track = ?",
                    (mid, name, str(cc.Track.COSTAR)),
                ) as cur:
                    recorded[(mid, name)] = [
                        (loads(r[0], {}).get("status_after"), str(r[1])) for r in await cur.fetchall()
                    ]

            def compute(
                page: list[tuple[int, str]] = page,
                recorded: dict[tuple[int, str], list[tuple[str | None, str]]] = recorded,
            ) -> list[cc.CastChange]:
                return [c for mid, name in page for c in worker.costar_changes(mid, name, recorded[(mid, name)])]

            await self._write(conn, await loop.run_in_executor(pool, compute), summary)

    async def _reviews(
        self,
        loop: asyncio.AbstractEventLoop,
        pool: ThreadPoolExecutor,
        worker: Worker,
        conn: aiosqlite.Connection,
    ) -> dict[str, Any]:
        def read() -> tuple[list[cc.ChangeReview], list[str], list[str]]:
            files = read_review_dir(self._review_dir)
            ids = {(number, variant): mid for mid, (number, variant, _r) in worker.book.films.items()}
            reviews = [
                r if r.metadata_id is not None else replace(r, metadata_id=ids.get((r.number, r.variant)))
                for r in files.reviews
            ]
            return reviews, files.read, files.skipped

        reviews, read_files, skipped = await loop.run_in_executor(pool, read)
        outcome = await cc.record_change_reviews(conn, reviews)
        return {"imported": len(outcome.ids), "already": outcome.skipped, "files": read_files, "skipped": skipped}
