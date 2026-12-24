"""(fork) 简介译文不合格 (人名没保住 / 漏译日文 / 不是译文 / 服务没给出译文而留着库里的中文) 时, 把这部片的重译排到刮削队列的队尾 (用户 2026-12-23 定).

- **何时排**: 问过模型而译文不合格时. 写库的刮削自己排; 放行调模型且自动采用的离线重算 (``RecomputeHandler``) 替它算出的片排.
  离线采用与只读缓存的重算没问过模型, 不排;
- **怎么排**: 只重译 (``parts=[translation]``) 的刮削, 优先级 ``RETRY_PRIORITY`` 低于其它刮削, 总在同类任务的队尾. 库里的旧译文即使合格也不沿用,
  否则要求重译而没译好的片只会留着旧译文. 上次那份不合格的译文在缓存里时照常读缓存: 读到它才再问一次, 与新译文比过取好的,
  期间同一原文在别处译成了就直接用; 上次没留下译文 (不是译文 / 服务没给出) 时简介跳过缓存, 免得读到更早的译文 (标题与标签照常用缓存);
- **怎么问**: 由翻译器定; 同样的请求多半得到同样的输出, 所以本机 sakura 模型每次换一种问法 (``llm/ask_style.py``);
- **几次**: 仍不合格就再排一次队尾, 最多 ``MAX_RETRIES`` 次, 之后留给人工 (影片照旧标「翻译失败」);
- **不算在内**: 翻译服务不可用 (连不上 / 超时 / 模型不存在) 且简介仍是原文的, 由 ``scheduler/auto_retranslate.py`` 在服务恢复后重译;
  它只找简介里还有假名的影片, 所以留着中文的归这里排.

连续多次不合格时重译任务暂缓出队, 见 ``scheduler/translation_hold.py``.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable

import structlog

from ..db.models import TaskType
from ..db.plot_translation import plot_is_untranslated
from ..enums import MetadataField
from ..llm.failures import TranslationFailureKind, TranslationRecorder
from ..llm.term_guard import compiled_term
from ..parsing import ContentType
from ..utils.language import has_han
from .models import CacheKind, PlotOutcome, ScrapePart, ScrapePayload
from .protocol import FollowupTask

logger = structlog.get_logger()

__all__ = ["MAX_RETRIES", "RETRY_PRIORITY", "mostly_chinese", "plot_outcome", "retry_followups"]

MAX_RETRIES = 3
"""一次不合格之后最多重译几次."""
RETRY_PRIORITY = -2
"""低于普通刮削 (0) 与自动采用 / 重做图片 (-1), 与兜底补抓同档; 同档内按创建时间, 所以是队尾."""


def plot_outcome(recorder: TranslationRecorder, failed: Collection[str]) -> PlotOutcome | None:
    """``recorder`` 是翻译阶段的收集器, ``failed`` 是翻译失败的字段. 没问过模型、或服务不可用而简介仍是原文时为 ``None``."""
    if str(MetadataField.PLOT) in failed:
        kinds = {event.kind for event in recorder.failures if event.field is MetadataField.PLOT}
        if TranslationFailureKind.NAMES_ALTERED in kinds:
            return PlotOutcome.NAMES_ALTERED
        if TranslationFailureKind.INVALID_OUTPUT in kinds:
            return PlotOutcome.INVALID_OUTPUT
        return PlotOutcome.UNAVAILABLE if recorder.plot_kept else None
    if recorder.plot_flawed:
        return PlotOutcome.FLAWED
    if recorder.plot_residue:
        return PlotOutcome.RESIDUE
    return PlotOutcome.OK if MetadataField.PLOT in recorder.answered else None


def retry_followups(
    outcome: PlotOutcome | None,
    *,
    metadata_id: int,
    number: str,
    content_type: ContentType,
    variant: str = "",
    media_file_id: int | None = None,
    retried: int = 0,
) -> list[FollowupTask]:
    """不合格时排下一次重译; ``retried`` 是已经重译过几次. 合格、没问过模型或次数用完时为空."""
    if outcome is None or outcome is PlotOutcome.OK:
        return []
    if retried >= MAX_RETRIES:
        logger.warning("plot translation retries exhausted", number=number, outcome=str(outcome), retries=retried)
        return []
    rejected_cached = outcome in (PlotOutcome.NAMES_ALTERED, PlotOutcome.RESIDUE)
    logger.info("plot translation retry queued", number=number, outcome=str(outcome), retry=retried + 1)
    payload = ScrapePayload(
        number=number,
        content_type=content_type,
        variant=variant,
        media_file_id=media_file_id,
        use_cache={CacheKind.metadata, CacheKind.trans} if rejected_cached else {CacheKind.metadata},
        parts={ScrapePart.translation},
        no_organize=True,
        translation_retry=retried + 1,
    )
    return [
        FollowupTask(
            key=f"translation-retry:{metadata_id}",
            task_type=TaskType.SCRAPE,
            payload=payload.model_dump(mode="json"),
            priority=RETRY_PRIORITY,
        )
    ]


def mostly_chinese(plot: str, names: Iterable[str]) -> bool:
    """去掉人名后主体是中文 (可以夹几个漏译的日文词): 重译失败时留着它, 不换成整篇日文原文."""
    text = plot
    for name in sorted({n for n in names if n}, key=len, reverse=True):
        text = compiled_term(name).sub("", text)
    return has_han(text) and not plot_is_untranslated(text)
