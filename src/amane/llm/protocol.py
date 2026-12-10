"""``Translator``: 管线依赖的翻译面."""

from typing import Protocol, runtime_checkable

from ..enums import Language, MetadataField


@runtime_checkable
class Translator(Protocol):
    async def translate(
        self, text: str, target: Language, field: MetadataField, *, use_cache: bool = True
    ) -> str | None:
        """无需翻译或失败时返回 ``None`` (调用方保留原值).

        ``use_cache=False`` 时跳过缓存读取, 但仍回写以刷新缓存.
        """
        ...


@runtime_checkable
class TranslationOutputs(Protocol):
    """可答「这段文本是不是翻译缓存里的某条译文」的翻译器 (带缓存的实现)."""

    async def is_cached_output(self, text: str, field: MetadataField) -> bool: ...


@runtime_checkable
class OverviewTranslator(Protocol):
    """能翻译演员简介的翻译器 (``LLMTranslator``); 与影片字段共用同一个实例的并发上限与缓存."""

    @property
    def model_name(self) -> str: ...

    def overview_prompt_digest(self, target: Language) -> str: ...

    async def translate_overview(self, text: str, target: Language, *, use_cache: bool = True) -> str | None:
        """失败返回 ``None`` (调用方保留原文); 调用方先判过原文确实需要翻译.

        实现可另收关键字参数 ``glossary`` (文中的片商 / 系列名, 只进提示词); 调用方只在非空时传, 故不写进协议."""
        ...
