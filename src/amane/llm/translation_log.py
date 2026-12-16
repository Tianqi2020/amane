"""影片字段翻译的逐次记录收集器: 刮削在翻译阶段外面套 ``translation_log()``, 每次 ``translate()`` 返回时记一条 ``TranslationEvent``,
刮削结束写进第二层 (``translation_records``). 缓存命中、调模型、简繁转换 (``zhconv``) 都记, 失败 (返回空) 不记.
记在 ``translate()`` 的返回处而不是调模型处: 并发合并的请求只有发起方真调了模型, 但每个调用方都拿到了译文."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime

from ..enums import Language, MetadataField

ZHCONV_MODEL = "zhconv"
"""简繁 / 地区词转换 (不调模型) 记的模型名."""


@dataclass(frozen=True, slots=True)
class TranslationEvent:
    field: MetadataField
    target: Language
    input_sha256: str
    prompt_sha256: str
    model: str
    model_basis: str
    output: str
    cache_hit: bool
    translated_at: datetime | None
    retry_strategy: str | None = None


_LOG: ContextVar[list[TranslationEvent] | None] = ContextVar("translation_log", default=None)


@contextmanager
def translation_log() -> Generator[list[TranslationEvent]]:
    """收集这段代码 (及它派生的任务) 里每次影片字段翻译的记录; 没套这个上下文时不收集."""
    events: list[TranslationEvent] = []
    token = _LOG.set(events)
    try:
        yield events
    finally:
        _LOG.reset(token)


def emit(event: TranslationEvent) -> None:
    events = _LOG.get()
    if events is not None:
        events.append(event)
