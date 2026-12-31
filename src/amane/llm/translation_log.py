"""影片字段翻译的逐次记录收集器: 刮削在翻译阶段外面套 ``translation_log()``, 每次 ``translate()`` 返回时记一条 ``TranslationEvent``,
刮削结束写进第二层 (``translation_records``). 缓存命中、调模型、简繁转换 (``zhconv``) 都记, 失败 (返回空) 不记.
记在 ``translate()`` 的返回处而不是调模型处: 并发合并的请求只有发起方真调了模型, 但每个调用方都拿到了译文."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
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
    stored: str | None = None
    """落库形态与 ``output`` 不同时的落库值 (``output`` 是带人名占位符的写法, 落库的是还原后的); 没有时落库值就是 ``output``."""
    fallback_from: str | None = None
    """(fork) ``model`` 是备用型号时, 当时的主用型号."""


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


def mark_stored(field: MetadataField, output: str, stored: str) -> None:
    """最近一条 ``output`` 为这份输出的 ``field`` 事件: 记下落库值 ``stored`` (译文带人名占位符, 落库的是还原后的写法, 二者不同才记).
    没套 ``translation_log()`` 或没有这样的事件时什么也不做."""
    events = _LOG.get()
    if events is None or stored == output:
        return
    for index in range(len(events) - 1, -1, -1):
        if events[index].field is field and events[index].output == output:
            events[index] = replace(events[index], stored=stored)
            return
