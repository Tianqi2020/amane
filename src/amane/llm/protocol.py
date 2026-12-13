"""``Translator``: 管线依赖的翻译面."""

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from ..enums import Language, MetadataField


@runtime_checkable
class Translator(Protocol):
    async def translate(
        self,
        text: str,
        target: Language,
        field: MetadataField,
        *,
        use_cache: bool = True,
        glossary: Sequence[str] = (),
    ) -> str | None:
        """无需翻译或失败时返回 ``None`` (调用方保留原值).

        ``use_cache=False`` 时跳过缓存读取, 但仍回写以刷新缓存. ``glossary`` 是文中出现的片商 / 系列名,
        只进提示词 (要求写成官方拉丁字母写法, 不音译成汉字).
        """
        ...


@runtime_checkable
class TranslationOutputs(Protocol):
    """可答「这段文本是不是翻译缓存里的某条译文」的翻译器 (带缓存的实现)."""

    async def is_cached_output(self, text: str, field: MetadataField) -> bool: ...


@runtime_checkable
class TranslationCacheWriter(Protocol):
    """可把指定译文写回缓存的翻译器 (带缓存的实现): 调用方在两份译文里选了较早的一份时, 用它盖掉重译回写的那份."""

    async def remember(
        self, text: str, target: Language, field: MetadataField, translation: str, *, glossary: Sequence[str] = ()
    ) -> None:
        """把 ``translation`` 记为 ``text`` 的缓存译文 (与 ``translate`` 同一个缓存键); 无缓存时什么都不做."""
        ...


@runtime_checkable
class OverviewTranslator(Protocol):
    """能翻译演员简介的翻译器 (``LLMTranslator``); 与影片字段共用同一个实例的并发上限与缓存."""

    @property
    def model_name(self) -> str: ...

    def overview_prompt_digest(self, target: Language, glossary: Sequence[str] = ()) -> str: ...

    async def translate_overview(
        self, text: str, target: Language, *, use_cache: bool = True, glossary: Sequence[str] = ()
    ) -> str | None:
        """失败返回 ``None`` (调用方保留原文); 调用方先判过原文确实需要翻译. ``glossary`` 同 ``Translator.translate``."""
        ...
