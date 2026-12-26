"""刮削时的标签翻译: 按译名表保证同一个原文永远得到同一个译名, 表里没有的才请翻译器翻.

目标是中文时只有含假名的标签走译名表与翻译器; 纯汉字标签只做确定的字形转换, 其余 (拉丁字母、数字、符号) 原样保留,
两者都不写译名表.
"""

import asyncio
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

import structlog

from .. import failures  # (fork)
from ..config import HotSettings
from ..db.models import FacetKind, TaskType
from ..db.repo_types import FacetChange, FacetRename, TagTranslationSnapshot
from ..db.repository import Repository
from ..enums import Language, MetadataField
from ..llm.protocol import Translator
from ..parsing import is_protected_vr_spelling
from ..utils.glyphs import is_chinese_target, to_target_glyphs
from ..utils.language import has_kana, tag_needs_translation
from ..utils.name_key import match_key
from ..utils.refusal import is_translation_refusal
from .nfo_field_sync import nfo_sync_payload

logger = structlog.get_logger()

_SYNC_CHUNK = 1000

MAX_TRANSLATION_LENGTH = 64
"""标签译名的长度上限; 超出的多半是模型把解释写了进去, 当作失败保留原文."""

_KANA_ATTEMPTS = 3
"""(fork) 目标是中文时译名里还有假名不算译好: 最多问这么多次 (后几次不用缓存), 仍有假名按失败处理."""


def _untranslated(text: str, target: Language) -> bool:
    """(fork) 中文译名里还有假名."""
    return is_chinese_target(target) and has_kana(text)


@dataclass(frozen=True)
class TagTranslationOutcome:
    tags: list[str]
    """译后去重保序的标签; 翻译失败的标签保持原文."""
    failed: bool
    """有标签需要翻译却没有拿到译文."""


def _is_vr(tag: str) -> bool:
    """VR 判定按写法整体相等 (见 ``parsing/file_info.py::is_vr``), 这类标签靠写法识别, 不翻译."""
    return is_protected_vr_spelling(tag)


def _clean_translation(text: str | None) -> str | None:
    """译名必须是单行短语; 空串、多行或过长都视为没有拿到译名."""
    if text is None:
        return None
    cleaned = text.strip()
    if not cleaned or "\n" in cleaned or "\r" in cleaned or len(cleaned) > MAX_TRANSLATION_LENGTH:
        return None
    return cleaned


def _wants_translation(tag: str, target: Language) -> bool:
    """标签要经译名表 / 翻译器: 非空、不是 VR 写法、``tag_needs_translation`` 为真."""
    return bool(tag.strip()) and not _is_vr(tag) and tag_needs_translation(tag.strip(), target)


def _pending_by_key(tags: list[str]) -> dict[str, str]:
    """比对键 → 去首尾空白的标签 (同键只留第一个)."""
    pending: dict[str, str] = {}
    for tag in tags:
        pending.setdefault(match_key(tag), tag.strip())
    return pending


def _exact(text: str) -> str:
    """精确写法比较: 只统一全半角与首尾空白, 不转简体."""
    return unicodedata.normalize("NFKC", text).strip()


class TagTranslator:
    """查表优先, 未命中才翻译并写表. 全程不抛: 失败的标签保留原文并在结果里标出.

    ``translator`` 为 ``None`` 时只查表: 表里没有的当作没拿到译名, 不问翻译器、不写表.
    """

    def __init__(self, repo: Repository, translator: Translator | None, *, persist: bool = True) -> None:
        self._repo = repo
        self._translator = translator
        self._persist = persist
        """假则只翻译不写译名表 (维护任务的试跑; 写表由调用方在确认译名可用后自己做)."""

    async def translate(self, tags: list[str], target: Language, *, use_cache: bool) -> TagTranslationOutcome:
        mapping = await self.translate_names(tags, target, use_cache=use_cache)
        out = [mapping[tag] or tag for tag in tags]
        return TagTranslationOutcome(tags=list(dict.fromkeys(out)), failed=any(mapping[tag] is None for tag in tags))

    async def translate_names(self, tags: Sequence[str], target: Language, *, use_cache: bool) -> dict[str, str | None]:
        """一批标签一次译完 (查表优先, 剩下的并发问翻译器): 标签 → 译名; 翻译失败的为 ``None``, 不需要翻译的是转成目标字形后的名字.

        与 ``translate`` 同一套规则, 区别是按名字返回, 调用方可逐个标签取用 (不必为每个标签各跑一遍查表).
        """
        # 比对键会把繁体转简体, 日文「時間停止」与译名「时间停止」同键: 先按标签自己的键查表 (命中就用表里的译名),
        # 没命中才看它是不是已经就是表里的某个译名 (精确写法比较, 不转简体), 是则原样保留.
        defined = {_exact(name) for name in await self._repo.tag_translated_names(target)}

        wanted = [t for t in tags if _wants_translation(t, target)]
        # 按比对键先去重再翻译: 写法只差全半角、中点的标签只问一次.
        pending = _pending_by_key(wanted)

        resolved = await self._resolve(pending, defined, target, use_cache=use_cache)
        glyph_only = is_chinese_target(target)
        # 目标是中文时纯汉字标签不进表, 但用户在面板手改过的行 (manual) 仍然生效: 只查表, 命中就用.
        manual: dict[str, str] = {}
        if glyph_only:
            others = [match_key(t) for t in tags if t not in wanted and t.strip() and not _is_vr(t) and not has_kana(t)]
            if others:
                rows = await self._repo.get_tag_translations(others, target)
                manual = {key: row.translated for key, row in rows.items() if row.manual}

        out: dict[str, str | None] = {}
        for tag in tags:
            if tag not in wanted:
                out[tag] = (manual.get(match_key(tag)) or self._glyphs(tag, target, defined)) if glyph_only else tag
            else:
                out[tag] = resolved.get(match_key(tag))
        return out

    async def resolve(self, tags: list[str], target: Language, *, use_cache: bool) -> dict[str, str | None]:
        """需要翻译的标签 (规则同 ``translate``) → 译名: 键为 ``match_key(标签)``; 翻译失败的为 ``None``.

        查表优先、表里没有的才问翻译器; 不需要翻译的标签不在结果里. 全程不抛.
        """
        defined = {_exact(name) for name in await self._repo.tag_translated_names(target)}
        pending = _pending_by_key([t for t in tags if _wants_translation(t, target)])
        return await self._resolve(pending, defined, target, use_cache=use_cache)

    @staticmethod
    def _glyphs(tag: str, target: Language, defined: set[str]) -> str:
        """目标是中文时的非翻译标签: 纯汉字转成目标字形, 其余 (VR、含假名的、拉丁字母与符号) 与表内译名原样保留."""
        if not tag.strip() or _is_vr(tag) or has_kana(tag) or _exact(tag) in defined:
            return tag
        return to_target_glyphs(tag, target)

    async def _resolve(
        self, pending: dict[str, str], defined: set[str], target: Language, *, use_cache: bool
    ) -> dict[str, str | None]:
        """比对键 → 译名; 已是定名的保持原样, 查不到且翻译失败的为 ``None``."""
        if not pending:
            return {}
        known = await self._repo.get_tag_translations(list(pending), target)
        resolved: dict[str, str | None] = {
            key: row.translated
            for key, row in known.items()
            # (fork) 自动译名还带假名、或是模型拒答句的重译
            if row.manual
            or not (_untranslated(row.translated, target) or is_translation_refusal(row.translated, row.source))
        }
        resolved.update({key: tag for key, tag in pending.items() if key not in known and _exact(tag) in defined})
        todo = {key: source for key, source in pending.items() if key not in resolved}
        if self._translator is None:
            resolved.update(dict.fromkeys(todo))
            return resolved
        results = await asyncio.gather(*(self._ask(source, target, use_cache=use_cache) for source in todo.values()))
        resolved.update(zip(todo, results, strict=True))
        return resolved

    async def _ask(self, source: str, target: Language, *, use_cache: bool) -> str | None:
        assert self._translator is not None
        translated = None
        for attempt in range(_KANA_ATTEMPTS):
            try:
                raw = await self._translator.translate(
                    source, target, MetadataField.TAGS, use_cache=use_cache and not attempt
                )
            except Exception as e:
                logger.warning("tag translation failed, keeping original", error=str(e))
                return None
            translated = _clean_translation(raw)
            if translated is None or not _untranslated(translated, target):
                break
            translated = None
        if translated is None:
            logger.warning("tag translation failed, keeping original")
            return None
        if not self._persist:
            return translated
        # 并发刮削同一个新标签时只有一行落表, 其余读回已有的那一行, 译名以表为准.
        row = await self._repo.add_tag_translation(source, translated, target)
        return row.translated


async def follow_tag_translations(
    repo: Repository,
    kind: FacetKind,
    change: FacetChange,
    *,
    review_id: int | None = None,
    mark_manual: bool = True,
    skip_manual: bool = False,
) -> None:
    """标签改名或合并后, 译名表里译名为旧名的行跟着改成新名, 之后刮削同一个原文得到的就是新名.

    给了 ``review_id`` (重名合并) 时, 把被改的行改动前的值记进审核行, 撤销时还原.
    ``mark_manual`` 为假 (机械的合并与补救) 时改过的行保持原来的 ``manual``, 只有用户手改才置位.
    ``skip_manual`` 为真时用户手改过的行 (``manual``) 不动.
    译名表跟随只是顺带: 任何失败只记警告, 不挡住后面的 NFO 同步.
    """
    if kind is not FacetKind.TAG:
        return
    changed: list[TagTranslationSnapshot] = []
    for rename in change.renames:
        try:
            with failures.watch("translation_follow", "改名后译名表没跟上"):
                changed.extend(
                    await repo.follow_tag_translation_rename(
                        rename.old, rename.new, mark_manual=mark_manual, skip_manual=skip_manual
                    )
                )
        except Exception as e:
            logger.warning("tag translation follow failed", old=rename.old, new=rename.new, error=str(e))
    if review_id is None or not changed:
        return
    try:
        with failures.watch("translation_snapshot", "改名的撤销快照没记下, 撤销时译名回不来"):
            await repo.record_facet_dedup_translation_rows(review_id, changed)
    except Exception as e:
        logger.warning("tag translation snapshot not recorded", review_id=review_id, error=str(e))


async def submit_rename_sync(repo: Repository, hot: HotSettings, pending: dict[int, list[tuple[str, str]]]) -> int:
    """把攒下的改名按「改名集合 → 实际受影响影片」分组, 每组提交同步任务 (每 1000 部影片一个); 返回提交的任务数.

    关了 ``facet_dedup.sync_nfo`` 时什么也不提交.
    """
    if not hot.facet_dedup.sync_nfo or not pending:
        return 0
    submitted = 0
    groups: dict[tuple[tuple[str, str], ...], list[int]] = defaultdict(list)
    for metadata_id, pairs in pending.items():
        groups[tuple(pairs)].append(metadata_id)
    for pairs, ids in groups.items():
        renames = [FacetRename(kind=FacetKind.TAG, old=old, new=new) for old, new in pairs]
        for start in range(0, len(ids), _SYNC_CHUNK):
            payload = nfo_sync_payload(renames, ids[start : start + _SYNC_CHUNK])
            if payload is not None:
                await repo.create_task(TaskType.NFO_FIELD_SYNC, payload, priority=-1)
                submitted += 1
    return submitted
