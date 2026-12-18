"""OUTPUTS_CHECK: 核对成果清单 (第三层 ``outputs.db``) 里的当前行和 NAS 现状 (丢了 / 被改了 / 被换了 / 一致).

只读、不改 NAS、不修复; 读 NAS 限速 (同一时刻读一个文件, 每秒不超过 ``max_per_second`` 个). 口径与状态见 ``library/outputs_check.py``.
逐行结果写进 ``outputs.db`` 的 ``output_checks`` (影片详情与数据管理页据此显示核对状态), 任务结果只带计数与前 200 条问题.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from typing import TYPE_CHECKING

import structlog

from ..library.outputs import OutputQuery, OutputsStore, get_outputs, output_key
from ..library.outputs_check import CheckStatus, check_batch
from ..observability.recorder import get_task_id
from .models import OutputsCheckPayload, OutputsCheckProblem, OutputsCheckResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..db.repository import Repository

logger = structlog.get_logger()

__all__ = ["OutputsCheckHandler"]

PROBLEM_LIMIT = 200
PROBLEM_DETAIL_LIMIT = 300
"""任务结果里每条问题的说明最多这么多字符; 完整说明留在 ``output_checks`` (影片详情 / 问题明细查看)."""
_SAVE_EVERY = 5


class OutputsCheckHandler(TaskHandler[OutputsCheckPayload, OutputsCheckResult]):
    def __init__(self, repo: Repository) -> None:
        super().__init__(payload_t=OutputsCheckPayload, result_t=OutputsCheckResult)
        self._repo = repo

    async def _query(self, store: OutputsStore, payload: OutputsCheckPayload) -> OutputQuery:
        libraries = await self._repo.list_libraries()
        store.register_libraries([(root, lib.id) for lib in libraries if lib.id is not None for root in lib.roots])
        query = OutputQuery(metadata_id=payload.metadata_id, kind=payload.kind)
        if payload.library_id is not None:
            library = next((lib for lib in libraries if lib.id == payload.library_id), None)
            query.library_id = payload.library_id
            query.library_root_key = output_key(library.path) if library is not None else None
        return query

    async def handle(self, payload: OutputsCheckPayload) -> TaskResult[OutputsCheckResult]:
        store = get_outputs()
        if not store.enabled:
            return TaskResult(False, error="成果清单未启用")
        started = time.monotonic()
        query = await self._query(store, payload)
        result = OutputsCheckResult()
        _, present_total = await asyncio.to_thread(store.list_rows, replace(query, present_only=True), limit=1)
        _, all_total = await asyncio.to_thread(store.list_rows, query, limit=1)
        result.not_expected = max(0, all_total - present_total)
        await self.report_progress(0, present_total, "outputs")
        reachable: dict[str, bool] = {}
        task_id = get_task_id()
        after = 0
        pending: list[tuple[int, str, int | None, str, str | None]] = []
        batch_size = max(1, payload.max_per_second)
        while True:
            rows = await asyncio.to_thread(store.checkable, query, after_id=after, limit=batch_size)
            if not rows:
                break
            checked = await asyncio.to_thread(
                check_batch, rows, max_per_second=payload.max_per_second, reachable=reachable
            )
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
            for row, outcome in checked:
                status = outcome.status.value
                result.scanned += 1
                setattr(result, status, getattr(result, status) + 1)
                lib_key = str(row["library_id"]) if row.get("library_id") is not None else "unknown"
                result.by_library.setdefault(lib_key, {}).setdefault(status, 0)
                result.by_library[lib_key][status] += 1
                result.by_kind.setdefault(row["kind"], {}).setdefault(status, 0)
                result.by_kind[row["kind"]][status] += 1
                pending.append((row["id"], stamp, task_id, status, outcome.detail))
                if outcome.status is not CheckStatus.OK:
                    if len(result.problems) < PROBLEM_LIMIT:
                        result.problems.append(
                            OutputsCheckProblem(
                                id=row["id"],
                                path=row["path"],
                                kind=row["kind"],
                                library_id=row.get("library_id"),
                                metadata_id=row.get("metadata_id"),
                                number=row.get("number"),
                                status=status,
                                detail=outcome.detail[:PROBLEM_DETAIL_LIMIT] if outcome.detail else None,
                            )
                        )
                    else:
                        result.truncated = True
            after = int(rows[-1]["id"])
            if len(pending) >= batch_size * _SAVE_EVERY or len(rows) < batch_size:
                await asyncio.to_thread(store.save_check, pending)
                pending = []
            await self.report_progress(result.scanned, present_total, "outputs")
        if pending:
            await asyncio.to_thread(store.save_check, pending)
        result.unreachable_roots = sorted(root for root, ok in reachable.items() if not ok)
        result.unrecorded = store.unrecorded
        result.duration_s = round(time.monotonic() - started, 2)
        logger.info(
            "outputs check completed",
            scanned=result.scanned,
            ok=result.ok,
            missing=result.missing,
            modified=result.modified,
            replaced=result.replaced,
            unreadable=result.unreadable,
        )
        return TaskResult(True, result=result)
