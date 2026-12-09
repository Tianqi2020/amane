"""刮削时的标签翻译: 按译名表保证同一个原文永远得到同一个译名, 表里没有的才请翻译器翻."""

import asyncio
from dataclasses import dataclass

import structlog

from ..db.repository import Repository
from ..enums import Language, MetadataField
from ..llm.protocol import Translator
from ..parsing import VR_TAGS
from ..utils.language import needs_llm_translation
from ..utils.name_key import match_key

logger = structlog.get_logger()

MAX_TRANSLATION_LENGTH = 64
"""标签译名的长度上限; 超出的多半是模型把解释写了进去, 当作失败保留原文."""


@dataclass(frozen=True)
class TagTranslationOutcome:
    tags: list[str]
    """译后去重保序的标签; 翻译失败的标签保持原文."""
    failed: bool
    """有标签需要翻译却没有拿到译文."""


def _is_vr(tag: str) -> bool:
    """VR 判定按写法整体相等 (见 ``parsing/file_info.py::is_vr``), 这类标签靠写法识别, 不翻译."""
    return tag.strip().casefold() in VR_TAGS


def _clean_translation(text: str | None) -> str | None:
    """译名必须是单行短语; 空串、多行或过长都视为没有拿到译名."""
    if text is None:
        return None
    cleaned = text.strip()
    if not cleaned or "\n" in cleaned or "\r" in cleaned or len(cleaned) > MAX_TRANSLATION_LENGTH:
        return None
    return cleaned


class TagTranslator:
    """查表优先, 未命中才翻译并写表. 全程不抛: 失败的标签保留原文并在结果里标出."""

    def __init__(self, repo: Repository, translator: Translator) -> None:
        self._repo = repo
        self._translator = translator

    async def translate(self, tags: list[str], target: Language, *, use_cache: bool) -> TagTranslationOutcome:
        # 按比对键先去重再翻译: 写法只差全半角、中点的标签只问一次.
        pending: dict[str, str] = {}
        for tag in tags:
            if tag.strip() and not _is_vr(tag) and needs_llm_translation(tag.strip(), target):
                pending.setdefault(match_key(tag), tag.strip())

        resolved = await self._resolve(pending, target, use_cache=use_cache)

        failed = False
        out: list[str] = []
        for tag in tags:
            value = tag.strip()
            if not value or _is_vr(tag):
                out.append(tag)
                continue
            if needs_llm_translation(value, target):
                translated = resolved.get(match_key(tag))
                if translated is None:
                    failed = True
                    out.append(tag)
                else:
                    out.append(translated)
                continue
            out.append(await self._convert_script(tag, target))
        return TagTranslationOutcome(tags=list(dict.fromkeys(out)), failed=failed)

    async def _convert_script(self, tag: str, target: Language) -> str:
        """已是目标语言的标签只做简繁转换 (翻译器内部走 zhconv, 不经 LLM); 失败保留原文."""
        try:
            converted = await self._translator.translate(tag.strip(), target, MetadataField.TAGS, use_cache=True)
        except Exception as e:
            logger.warning("tag script conversion failed, keeping original", error=str(e))
            return tag
        return converted or tag

    async def _resolve(self, pending: dict[str, str], target: Language, *, use_cache: bool) -> dict[str, str | None]:
        """比对键 → 译名; 查不到且翻译失败的为 ``None``."""
        if not pending:
            return {}
        known = await self._repo.get_tag_translations(list(pending), target)
        resolved: dict[str, str | None] = {key: row.translated for key, row in known.items()}
        todo = {key: source for key, source in pending.items() if key not in known}
        results = await asyncio.gather(*(self._ask(source, target, use_cache=use_cache) for source in todo.values()))
        resolved.update(zip(todo, results, strict=True))
        return resolved

    async def _ask(self, source: str, target: Language, *, use_cache: bool) -> str | None:
        try:
            raw = await self._translator.translate(source, target, MetadataField.TAGS, use_cache=use_cache)
        except Exception as e:
            logger.warning("tag translation failed, keeping original", error=str(e))
            return None
        translated = _clean_translation(raw)
        if translated is None:
            logger.warning("tag translation failed, keeping original")
            return None
        # 并发刮削同一个新标签时只有一行落表, 其余读回已有的那一行, 译名以表为准.
        row = await self._repo.add_tag_translation(source, translated, target)
        return row.translated
