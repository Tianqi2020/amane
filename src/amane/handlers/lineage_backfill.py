"""LINEAGE_BACKFILL: 第二层存量补记 (只读主库与 ``translations.db``, 只写 ``lineage.db``; 可取消、可重跑).

步骤由 ``payload.steps`` 选 (空 = 全部). (fork, Q336) ``cast``: 演员表改动依据补记 (``lineage/cast_backfill.py``), 不受译文缓存为空影响.

1. 按组字段 (``r18dev:jp`` 这类) 来源行漏写的快照哈希: 就地补回, 记进 ``lineage_repairs`` (见 ``LineageStore.repair_group_payload_sha``).
2. 存量译文补记: 对每部片当前的标题 / 简介 / 标签, 在译文缓存里找输出完全相等的行, 找到就写一条 ``source='backfill'``、``cache_hit=1`` 的
   翻译记录 (输入哈希、提示词哈希、模型、依据、时间都取自缓存行; 旧行时间可能为空). 同一个输出对应多条缓存行时取译文时间最近的一条并在备注里写「多条候选」.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..enums import MetadataField
from ..lineage import runtime as lineage_runtime
from ..lineage.recorder import TRANSLATED_FIELDS
from .models import LineageBackfillPayload, LineageBackfillResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..db.repository import Repository
    from ..lineage.cast_backfill import CastBackfill
    from ..llm.cache import CacheRow, TranslationCache

logger = structlog.get_logger()

__all__ = ["LineageBackfillHandler"]

_PAGE = 200
_BASIS_BACKFILL_UNKNOWN = "unknown"


def _pick(candidates: list[CacheRow], model: str | None = None) -> CacheRow:
    """多条候选: 先取与这部片刮削来历里记的翻译模型相同的, 其次译文时间最近的 (没有时间的排后), 再按模型名定序, 结果稳定."""
    return max(candidates, key=lambda c: (model is not None and c.model == model, c.translated_at or "", c.model))


class LineageBackfillHandler(TaskHandler[LineageBackfillPayload, LineageBackfillResult]):
    def __init__(self, repo: Repository, cache: TranslationCache | None, *, cast: CastBackfill | None = None) -> None:
        super().__init__(payload_t=LineageBackfillPayload, result_t=LineageBackfillResult)
        self._repo = repo
        self._cache = cache
        self._cast = cast

    async def handle(self, payload: LineageBackfillPayload) -> TaskResult[LineageBackfillResult]:
        store = lineage_runtime.get_store()
        if store is None:
            return TaskResult(False, error="第二层记录库未启用")
        steps = set(payload.steps) or {"group_sha", "translations", "cast"}
        if "cast" in payload.steps and self._cast is None:
            return TaskResult(False, error="没有数据目录, 演员表改动补记跑不了")
        result = LineageBackfillResult()
        if "group_sha" in steps:
            result.group_sha_filled = await store.repair_group_payload_sha()
        if "cast" in steps and self._cast is not None:
            await store.connection()  # 第二层的表先建好
            result.cast = await self._cast.run(Path(store.path), self._cast_progress)
        if "translations" not in steps:
            return TaskResult(True, result=result)
        await self.report_progress(0, 0, "translations")
        if self._cache is None:
            return TaskResult(True, result=result)

        by_field: dict[MetadataField, dict[str, list[CacheRow]]] = {}
        for field in TRANSLATED_FIELDS:
            index: dict[str, list[CacheRow]] = {}
            for row in await self._cache.rows(field):
                index.setdefault(row.translation, []).append(row)
            by_field[field] = index

        total = await self._repo.count_metadata_rows()
        done = 0
        after = 0
        while True:
            page = await self._repo.list_translation_candidates(after, _PAGE)
            if not page:
                break
            batch: list[tuple[str, str, str, list[dict[str, object]], str | None]] = []
            for movie in page:
                for field in TRANSLATED_FIELDS:
                    if field is MetadataField.TAGS:
                        items = list(movie.tags)
                    else:
                        value = movie.title if field is MetadataField.TITLE else movie.plot
                        items = [value] if value else []
                    spec = self._field_rows(movie.id, field, items, by_field[field], movie.model, result)
                    if spec is not None:
                        rows, note = spec
                        batch.append((movie.number, movie.variant, field.value, rows, note))
            # 一页的译文记录一个事务提交
            for (_n, _v, _f, _r, note), written in zip(
                batch, await store.record_translation_batch(batch, source="backfill"), strict=True
            ):
                if written is None:  # (fork) 写不进去, 已记任务问题
                    continue
                if written == 0:
                    result.already_recorded += 1
                    continue
                result.translations_matched += 1
                if note is not None:
                    result.translations_ambiguous += 1
            after = page[-1].id
            done += len(page)
            result.metadata_scanned += len(page)
            await self.report_progress(done, total, "translations")
        logger.info(
            "lineage backfill completed",
            group_sha_filled=result.group_sha_filled,
            matched=result.translations_matched,
            ambiguous=result.translations_ambiguous,
            unmatched=result.unmatched_fields,
        )
        return TaskResult(True, result=result)

    async def _cast_progress(self, done: int, total: int) -> None:
        await self.report_progress(done, total, "cast")

    @staticmethod
    def _field_rows(
        metadata_id: int,
        field: MetadataField,
        items: list[str],
        index: dict[str, list[CacheRow]],
        model: str | None,
        result: LineageBackfillResult,
    ) -> tuple[list[dict[str, object]], str | None] | None:
        """一个字段要补记的译文记录与备注; 缓存里一条也对不上返回 ``None`` (有值但对不上计入 ``unmatched_fields``)."""
        rows: list[dict[str, object]] = []
        ambiguous = False
        for position, item in enumerate(items):
            candidates = index.get(item)
            if not candidates:
                continue
            ambiguous = ambiguous or len(candidates) > 1
            chosen = _pick(candidates, model)
            rows.append(
                {
                    "metadata_id": metadata_id,
                    "item_index": position,
                    "target": chosen.target,
                    "input_sha256": chosen.text_hash,
                    "source_key": None,
                    "payload_sha256": None,
                    "prompt_sha256": chosen.prompt_hash,
                    "model": chosen.model,
                    "model_basis": chosen.model_basis or _BASIS_BACKFILL_UNKNOWN,
                    "output": item,
                    "output_sha256": hashlib.sha256(item.encode("utf-8")).hexdigest(),
                    "cache_hit": 1,
                    "translated_at": chosen.translated_at,
                    "retry_strategy": chosen.retry_strategy,
                    "fallback_from": chosen.fallback_from,
                }
            )
        if not rows:
            if items:
                result.unmatched_fields += 1
            return None
        return rows, "多条候选" if ambiguous else None
