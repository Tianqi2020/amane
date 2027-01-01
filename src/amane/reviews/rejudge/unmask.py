"""打码还原待审的重审 (``unmask_records`` 里 ``pending > 0`` 的当前行).

用库里已存的各来源快照 (``metadata.raw``) 与人工判定, 按现行规则把这一行的原文重新还原一遍 (与刮削同一条路径 ``unmask_value``):
紧挨字检查放宽、同片证据 (别的字段 / 来源里同一处上下文的未打码写法) 都是离线就能判的.

- 待审处减少了, 标题 / 系列又仍是记录里的还原值、没被锁 -> ``AUTO``: 字段写成新的还原值, 旧记录标取代、新记录另起一行,
  日志可在审核页撤销 (用户也可以对每一处改判);
- 待审处减少了, 但字段是简介 (入库的是译文) 或值已不是记录里的样子 -> ``NEEDS_RESCRAPE`` (重刮才写进库);
- 没有变化、还有要问模型的处 (候选不止一个, 规则 / 词表 / 证据选出的字只作参考, 或没有可用候选、只问是不是审查打码的
  「保留原样」题, 见 ``unmask_llm.askable``) -> ``NEEDS_MODEL`` (只计数; 大模型在刮削 / 重刮时才调, 见 ``aggregate/unmask_llm.py``);
- 其余沿用旧做法: 词表变了 -> ``NEEDS_RESCRAPE``, 没变 -> ``KEEP``.

重审从不改人工判定 (``unmask_decisions``、全库的 ``unmask_word_decisions``, 后者与刮削一样套进还原). 不联网、不调大模型.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from sqlmodel import col

from ...aggregate.unmask import (
    FieldUnmask,
    UnmaskOptions,
    UnmaskSpan,
    dmm_series_id_of,
    load_lexicon,
    original_sha256,
    unmask_value,
)
from ...aggregate.unmask_llm import count_askable
from ...aggregate.unmask_word import WordDecisions, apply_word_decisions, keep_filled
from ...db.models import UnmaskRecord
from ...db.repos.unmask import decisions_by_field
from ...enums import MetadataField
from .protocol import (
    ApplyResult,
    RejudgeContext,
    RejudgeKind,
    RejudgeOutcome,
    RejudgeScope,
    RejudgeVerdict,
)
from .rows import snapshot_of

if TYPE_CHECKING:
    from ...config import HotSettings
    from ...db.repository import Repository

_COLUMNS = ("pending", "lexicon_version", "original_hash", "restored", "superseded_at", "field")
_WRITABLE = (MetadataField.TITLE, MetadataField.SERIES)
"""离线能直接写进库的字段; 简介入库的是译文, 要重刮."""


def _options(hot: HotSettings) -> UnmaskOptions:
    return UnmaskOptions(
        lexicon_auto=hot.unmask.lexicon_auto, maker_masks=hot.unmask.maker_masks, minor_words=hot.unmask.minor_words
    )


class UnmaskRejudger:
    kind = RejudgeKind.UNMASK

    def __init__(self, repo: Repository, hot: HotSettings) -> None:
        self._repo = repo
        self._hot = hot
        self._records: dict[int, FieldUnmask] = {}
        """``judge_all`` 判出要写的新记录 (``apply`` 用)."""
        self._words: WordDecisions | None = None
        """(fork) 全库人工判定, 一次重审读一次."""

    async def _rows(self, ids: Sequence[int] | None, metadata_ids: Sequence[int] | None = None) -> list[UnmaskRecord]:
        return await self._repo.rejudge_rows(
            "unmask_records",
            where=[col(UnmaskRecord.pending) > 0, col(UnmaskRecord.superseded_at).is_(None)],
            ids=ids,
            metadata_ids=metadata_ids,
        )

    async def candidates(self, scope: RejudgeScope) -> list[int]:
        return [r.id for r in await self._rows(scope.ids, scope.metadata_ids) if r.id is not None]

    async def digest(self, scope: RejudgeScope) -> list[tuple[int, str]]:
        return [
            (r.id, snapshot_of(r, _COLUMNS))
            for r in await self._rows(scope.ids, scope.metadata_ids)
            if r.id is not None
        ]

    def group_of(self, row_id: int) -> str:
        return ""

    async def judge_all(self, ids: Sequence[int]) -> list[RejudgeVerdict]:
        if not ids:
            return []
        out: list[RejudgeVerdict] = []
        for row in await self._rows(ids):
            assert row.id is not None
            out.append(await self._judge_row(row))
        return out

    async def _judge_row(self, row: UnmaskRecord) -> RejudgeVerdict:
        assert row.id is not None
        meta = await self._repo.get_metadata(row.metadata_id)
        number = meta.number if meta is not None else str(row.metadata_id)
        base = {"field": row.field.value, "pending": row.pending}

        def verdict(outcome: RejudgeOutcome, reason: str, **detail: object) -> RejudgeVerdict:
            assert row.id is not None
            return RejudgeVerdict(
                row_id=row.id,
                outcome=outcome,
                subject=f"{number} · {row.field.value}",
                reason=reason,
                detail={**base, **detail},
                snapshot=snapshot_of(row, _COLUMNS),
                metadata_id=row.metadata_id,
            )

        if meta is not None and row.field is not MetadataField.TAGS and self._hot.unmask.enabled:
            decisions, _ = decisions_by_field(await self._repo.list_unmask_decisions(row.metadata_id))
            mine = decisions.get((row.field, original_sha256(row.original)))
            lexicon = load_lexicon()
            dmm_series_id = dmm_series_id_of(meta.raw or {}) if row.field is MetadataField.SERIES else ""
            restored, spans = unmask_value(
                row.original,
                meta.raw or {},
                row.field,
                (meta.field_sources or {}).get(str(row.field)),
                _options(self._hot),
                mine,
                lexicon,
                await self._repo.series_catalog_mgstage_name(dmm_series_id) if dmm_series_id else "",
            )
            record = FieldUnmask(
                field=row.field, original=row.original, restored=restored, spans=spans, lexicon_version=lexicon.version
            )
            if self._words is None:
                self._words = await self._repo.list_unmask_word_decisions()
            [record] = apply_word_decisions([record], self._words)
            stored = FieldUnmask(
                field=row.field,
                original=row.original,
                restored=row.restored,
                spans=[UnmaskSpan.model_validate(item) for item in row.spans],
            )
            [record] = keep_filled([record], [stored], self._words)
            left = record.pending
            resolved = row.pending - left
            asking = count_askable([record], self._hot.unmask.min_fill_confidence)
            if resolved > 0:
                tail = f", 还剩 {left} 处" + (f" (其中需大模型 {asking} 处)" if asking else "")
                reason = f"按新规则离线判出 {resolved} 处{tail}"
                detail = {"resolved": resolved, "remaining": left, "needs_model": asking}
                current = getattr(meta, str(row.field), None)
                locked = row.field.value in (meta.locked_fields or [])
                if row.field in _WRITABLE and current == row.restored and not locked:
                    self._records[row.id] = record
                    return verdict(RejudgeOutcome.AUTO, reason, **detail)
                return verdict(
                    RejudgeOutcome.NEEDS_RESCRAPE,
                    f"{reason}; 简介入库的是译文 / 字段已改动或锁定, 要重刮才写进库",
                    **detail,
                )
            if asking:
                return verdict(
                    RejudgeOutcome.NEEDS_MODEL,
                    f"需大模型 {asking} 处 (候选不止一个, 或规则 / 词表 / 证据选出的字只作参考, 或没有可用候选、要问是不是审查打码; 大模型在刮削 / 重刮时才调)",
                    needs_model=asking,
                )
            return verdict(RejudgeOutcome.KEEP, "仍需人工: 规则、证据与大模型都定不了的打码处")
        if row.field is MetadataField.TAGS and row.lexicon_version != load_lexicon().version:
            return verdict(RejudgeOutcome.NEEDS_RESCRAPE, "词表已更新, 要重刮才会按新词表重算")
        if meta is not None and row.field is not MetadataField.TAGS and not self._hot.unmask.enabled:
            return verdict(RejudgeOutcome.KEEP, "打码还原没开启, 这次没有重判")
        return verdict(RejudgeOutcome.KEEP, "词表与判定依据没变, 离线无法重算")

    async def apply(self, verdict: RejudgeVerdict, ctx: RejudgeContext) -> ApplyResult:
        record = self._records.get(verdict.row_id)
        if verdict.outcome is not RejudgeOutcome.AUTO or record is None:
            return ApplyResult(applied=False)
        log_id = await ctx.repo.settle_unmask_rejudge(
            verdict.row_id,
            snapshot=verdict.snapshot,
            columns=_COLUMNS,
            record=record,
            task_id=ctx.task_id,
            outcome=verdict.outcome.value,
            reason=verdict.reason,
        )
        return ApplyResult(applied=log_id is not None, log_ids=[log_id] if log_id is not None else [])
