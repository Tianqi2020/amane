"""OUTPUTS_STALE_CHECK: NFO 过期检查. 成果清单里每份 NFO 的当前行记着写出时的依据 (值 / 来源 / 设置), 这里拿它对照主库现状, 判断这份 NFO 还是不是最新.

只读 ``outputs.db`` / ``lineage.db`` / 主库, **不读 NAS** (所以与整理等任务不互斥), 不改任何文件, 不排整理 (整理只由用户本人发起). 状态与口径见 ``lineage/basis.py::classify``;
结果逐行写进 ``outputs.db`` 的 ``output_staleness`` (影片详情与数据管理页据此显示「需要重写」), 任务结果只带计数与前 200 条「需要重写」.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING

import structlog

from ..library.outputs import OutputQuery, OutputsStore, get_outputs, output_key
from ..lineage.basis import classify
from ..localized_names.nfo import nfo_view  # (fork)
from ..observability.recorder import get_task_id
from .models import OutputsStaleCheckPayload, OutputsStaleCheckResult, OutputsStaleProblem
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from ..config import NameZhConfig, NfoConfig
    from ..db.models import Metadata
    from ..db.repository import Repository
    from ..enums import DownloadableResource

logger = structlog.get_logger()

__all__ = ["OutputsStaleCheckHandler"]

PROBLEM_LIMIT = 200
_BATCH = 200
NEEDS_REWRITE = ("stale_values", "stale_settings")


class OutputsStaleCheckHandler(TaskHandler[OutputsStaleCheckPayload, OutputsStaleCheckResult]):
    def __init__(
        self,
        repo: Repository,
        nfo_config: Callable[[], NfoConfig],
        name_zh: Callable[[], NameZhConfig] | None = None,  # (fork) 名称中文版: 按写进 NFO 的那份副本比对
        download_kinds: Callable[[], Collection[DownloadableResource]] | None = None,  # (fork) 没拿到的网址不进副本
        list_sources: Callable[[], bool] = lambda: False,  # (fork) 合集的简介写不写收录的番号
    ) -> None:
        super().__init__(payload_t=OutputsStaleCheckPayload, result_t=OutputsStaleCheckResult)
        self._repo = repo
        self._nfo_config = nfo_config
        self._name_zh = name_zh
        self._download_kinds = download_kinds
        self._list_sources = list_sources
        self._copy_kinds: dict[int, frozenset[DownloadableResource]] = {}  # (fork) 各库复制进库路径的种类

    async def _query(self, store: OutputsStore, payload: OutputsStaleCheckPayload) -> OutputQuery:
        libraries = await self._repo.list_libraries()
        self._copy_kinds = {lib.id: frozenset(lib.copy_resources) for lib in libraries if lib.id is not None}  # (fork)
        store.register_libraries([(root, lib.id) for lib in libraries if lib.id is not None for root in lib.roots])
        query = OutputQuery(metadata_id=payload.metadata_id, metadata_ids=payload.metadata_ids)
        if payload.library_id is not None:
            library = next((lib for lib in libraries if lib.id == payload.library_id), None)
            query.library_id = payload.library_id
            query.library_root_key = output_key(library.path) if library is not None else None
        return query

    async def handle(self, payload: OutputsStaleCheckPayload) -> TaskResult[OutputsStaleCheckResult]:
        store = get_outputs()
        if not store.enabled:
            return TaskResult(False, error="成果清单未启用")
        started = time.monotonic()
        query = await self._query(store, payload)
        options = self._nfo_config()
        result = OutputsStaleCheckResult()
        total = (await asyncio.to_thread(store.list_rows, _nfo_present(query), limit=1))[1]
        await self.report_progress(0, total, "outputs")
        task_id = get_task_id()
        after = 0
        while True:
            rows = await asyncio.to_thread(store.stale_candidates, query, after_id=after, limit=_BATCH)
            if not rows:
                break
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
            pending: list[tuple[int, str, int | None, str, str | None, str | None]] = []
            cache: dict[int, Metadata | None] = {}
            for row in rows:
                metadata_id = row.get("metadata_id")
                if metadata_id is not None and metadata_id not in cache:
                    cache[metadata_id] = await self._repo.get_metadata(metadata_id)
                metadata = cache.get(metadata_id) if metadata_id is not None else None
                genders = await self._repo.get_film_actor_genders(metadata) if metadata is not None else None
                if metadata is not None and self._name_zh is not None:  # (fork)
                    kinds = self._download_kinds() if self._download_kinds is not None else ()
                    local = self._copy_kinds.get(row["library_id"], frozenset()) if row.get("library_id") else ()
                    view = await nfo_view(
                        self._repo, self._name_zh(), metadata, genders, kinds, local, list_sources=self._list_sources()
                    )
                    metadata, genders = view.metadata, view.actor_genders
                verdict = await classify(row, metadata, options, genders)
                result.checked += 1
                result.counts[verdict.status] = result.counts.get(verdict.status, 0) + 1
                lib_key = str(row["library_id"]) if row.get("library_id") is not None else "unknown"
                bucket = result.by_library.setdefault(lib_key, {})
                bucket[verdict.status] = bucket.get(verdict.status, 0) + 1
                for name in verdict.changed_fields:
                    result.by_field[name] = result.by_field.get(name, 0) + 1
                pending.append(
                    (row["id"], stamp, task_id, verdict.status, json.dumps(verdict.changed_fields), verdict.detail)
                )
                if verdict.status in NEEDS_REWRITE:
                    if len(result.problems) < PROBLEM_LIMIT:
                        result.problems.append(
                            OutputsStaleProblem(
                                id=row["id"],
                                path=row["path"],
                                library_id=row.get("library_id"),
                                metadata_id=metadata_id,
                                number=row.get("number"),
                                status=verdict.status,
                                changed_fields=verdict.changed_fields,
                            )
                        )
                    else:
                        result.truncated = True
            after = int(rows[-1]["id"])
            await asyncio.to_thread(store.save_staleness, pending)
            await self.report_progress(result.checked, total, "outputs")
        result.duration_s = round(time.monotonic() - started, 2)
        logger.info("outputs stale check completed", checked=result.checked, counts=result.counts)
        return TaskResult(True, result=result)


def _nfo_present(query: OutputQuery) -> OutputQuery:
    return OutputQuery(
        metadata_id=query.metadata_id,
        metadata_ids=query.metadata_ids,
        library_id=query.library_id,
        library_root_key=query.library_root_key,
        kind="nfo",
        present_only=True,
    )
