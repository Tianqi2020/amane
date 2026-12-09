"""翻译库里还含假名、译名表里没有对应条目的标签, 不重刮.

翻译走刮削同一个 ``TagTranslator`` (查表优先、同一个提示词与译名清洗规则, 见 ``handlers/tag_translation.py``);
译名可用 (不含假名) 才写译名表 (非手动) 并把库里的标签改名 / 并入已有标签, 改名与译名表跟随复用补救任务那一套
(``move_library_tag`` + ``follow_tag_translations``), 改名后按 ``facet_dedup.sync_nfo`` 提交 NFO 同步.
改库前先做数据库在线备份; 备份不成功就什么也不改. ``dry_run`` 只翻译出清单, 不写表、不改库、不备份.
译名表里已有的行 (含用户手改的 ``manual`` 行) 不是候选, 永远不会被覆盖.
"""

import asyncio
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path

import structlog

from ..config import HotSettings
from ..db.models import FacetKind
from ..db.repo_types import FacetDedupEntity
from ..db.repository import Repository
from ..db.sqlite_migrate import BACKUP_DIRNAME, backup_sqlite_database
from ..enums import Language, MetadataField
from ..llm.protocol import Translator
from ..parsing import is_protected_vr_spelling
from ..utils.glyphs import is_chinese_target, to_target_glyphs
from ..utils.language import has_kana, tag_needs_translation
from ..utils.name_key import match_key
from .models import (
    TagTranslateLeftoverItem,
    TagTranslateLeftoverPayload,
    TagTranslateLeftoverResult,
    TagTranslateLeftoverStatus,
)
from .protocol import TaskHandler, TaskResult
from .tag_translation import TagTranslator, follow_tag_translations
from .tag_translation_repair import submit_rename_sync

logger = structlog.get_logger()

__all__ = ["TagTranslateLeftoverHandler"]

_BACKUP_KEEP = 5
_DB_FILENAME = "amane.db"
Status = TagTranslateLeftoverStatus


class TagTranslateLeftoverHandler(TaskHandler[TagTranslateLeftoverPayload, TagTranslateLeftoverResult]):
    def __init__(
        self, repo: Repository, hot: HotSettings, translator: Translator | None, *, data_dir: Path | None = None
    ) -> None:
        super().__init__(payload_t=TagTranslateLeftoverPayload, result_t=TagTranslateLeftoverResult)
        self._repo = repo
        self._hot = hot
        self._translator = translator
        self._data_dir = data_dir

    async def handle(self, payload: TagTranslateLeftoverPayload) -> TaskResult[TagTranslateLeftoverResult]:
        target = self._hot.scraping.field_language.get(MetadataField.TAGS)
        if target is None or MetadataField.TAGS not in self._hot.llm.translate_fields:
            return TaskResult(
                success=False, error="标签翻译未开启 (llm.translate_fields 不含标签, 或没有设置标签的目标语言)"
            )
        if self._translator is None:
            return TaskResult(success=False, error="翻译器不可用: 大模型翻译未启用或没有配置密钥")

        result = TagTranslateLeftoverResult(dry_run=payload.dry_run)
        await self.report_progress(0, 4, "找出需要翻译的标签")
        groups = await self._candidates(target)
        result.candidates = len(groups)
        if not groups:
            return TaskResult(success=True, result=result)

        await self.report_progress(1, 4, f"翻译 {len(groups)} 个标签")
        translator = TagTranslator(self._repo, self._translator, persist=False)
        resolved = await translator.resolve([g[0].name for g in groups.values()], target, use_cache=True)

        plan: list[tuple[str, list[FacetDedupEntity], str]] = []
        for key, entities in groups.items():
            first = entities[0]
            films = sum(e.count for e in entities)
            translated = resolved.get(key)
            if translated is None:
                result.items.append(
                    TagTranslateLeftoverItem(source=first.name, films=films, status=Status.FAILED, reason="翻译失败")
                )
            elif has_kana(translated):
                result.items.append(
                    TagTranslateLeftoverItem(
                        source=first.name,
                        translated=translated,
                        films=films,
                        status=Status.SKIPPED,
                        reason="译名仍含假名",
                    )
                )
            else:
                plan.append((key, entities, translated))
        all_names = await self._all_tag_names()

        if payload.dry_run:
            for _key, entities, translated in plan:
                new_name = self._new_name(translated, target)
                result.items.append(self._planned(entities, translated, new_name, new_name in all_names))
                all_names.add(new_name)
            self._tally(result)
            return TaskResult(success=True, result=result)

        if plan:
            backup = await self._backup()
            if backup is None:
                return TaskResult(success=False, error="数据库备份失败 (或没有数据目录), 未改动任何东西")
            result.backup = str(backup)
        await self.report_progress(2, 4, "写译名表并改库里的标签")
        pending: dict[int, list[tuple[str, str]]] = {}
        metadata_ids: set[int] = set()
        changed_tags = 0
        try:
            for _key, entities, translated in plan:
                new_name = self._new_name(translated, target)
                item = await self._apply(entities, translated, new_name, target, new_name in all_names, pending)
                result.items.append(item[0])
                metadata_ids.update(item[1])
                if item[0].status is Status.CHANGED:
                    changed_tags += 1
                    all_names.add(new_name)
        finally:
            # 中途失败也要把已经改成的同步提交掉.
            await self.report_progress(3, 4, "提交 NFO 同步")
            result.nfo_sync_tasks = await submit_rename_sync(self._repo, self._hot, pending)
        result.tags_changed = changed_tags
        result.metadata_affected = len(metadata_ids)
        self._tally(result)
        await self.report_progress(4, 4, "完成")
        return TaskResult(success=True, result=result)

    async def _candidates(self, target: Language) -> dict[str, list[FacetDedupEntity]]:
        """比对键 → 库里含假名、需要翻译、译名表里没有条目的标签 (按影片数从多到少, 写法不同的同键标签归一组)."""
        table = await self._repo.tag_translation_map(target)
        groups: dict[str, list[FacetDedupEntity]] = defaultdict(list)
        for entity in sorted(await self._repo.list_facet_dedup_entities(FacetKind.TAG), key=lambda e: (-e.count, e.id)):
            name = entity.name
            if not has_kana(name) or is_protected_vr_spelling(name) or not tag_needs_translation(name.strip(), target):
                continue
            key = match_key(name)
            if key in table:
                continue
            groups[key].append(entity)
        return dict(sorted(groups.items(), key=lambda kv: (-sum(e.count for e in kv[1]), kv[0])))

    async def _all_tag_names(self) -> set[str]:
        return {e.name for e in await self._repo.list_facet_dedup_entities(FacetKind.TAG)}

    @staticmethod
    def _new_name(translated: str, target: Language) -> str:
        """库里用的名字: 译名转目标字形 (与补救任务一致); 译名表里仍存翻译器给的原样."""
        return to_target_glyphs(translated, target) if is_chinese_target(target) else translated

    @staticmethod
    def _planned(
        entities: Sequence[FacetDedupEntity], translated: str, new_name: str, merged: bool
    ) -> TagTranslateLeftoverItem:
        return TagTranslateLeftoverItem(
            source=entities[0].name,
            translated=translated,
            new_name=new_name,
            films=sum(e.count for e in entities),
            merged=merged,
            status=Status.PLANNED,
        )

    @staticmethod
    def _tally(result: TagTranslateLeftoverResult) -> None:
        ok = (Status.PLANNED, Status.CHANGED)
        result.translated = sum(1 for i in result.items if i.status in ok)
        result.merged = sum(1 for i in result.items if i.status in ok and i.merged)
        result.failed = sum(1 for i in result.items if i.status is Status.FAILED)
        result.skipped = sum(1 for i in result.items if i.status is Status.SKIPPED)

    async def _backup(self) -> Path | None:
        if self._data_dir is None:
            return None
        try:
            return await asyncio.to_thread(
                backup_sqlite_database,
                self._data_dir / _DB_FILENAME,
                dest_dir=self._data_dir / BACKUP_DIRNAME,
                keep=_BACKUP_KEEP,
                label="tag-translate",
            )
        except Exception:
            logger.error("tag translate leftover backup failed", exc_info=True)
            return None

    async def _apply(
        self,
        entities: Sequence[FacetDedupEntity],
        translated: str,
        new_name: str,
        target: Language,
        merged: bool,
        pending: dict[int, list[tuple[str, str]]],
    ) -> tuple[TagTranslateLeftoverItem, set[int]]:
        source = entities[0].name
        films = sum(e.count for e in entities)

        def item(status: Status, reason: str | None = None, *, did_merge: bool = False) -> TagTranslateLeftoverItem:
            return TagTranslateLeftoverItem(
                source=source,
                translated=translated,
                new_name=new_name if status is Status.CHANGED else None,
                films=films,
                merged=did_merge,
                status=status,
                reason=reason,
            )

        alias_target = await self._repo.tag_alias_target(new_name)
        if alias_target is not None and alias_target != new_name:
            return item(Status.SKIPPED, f"新名会被别名规则改走 ({new_name} → {alias_target})"), set()
        try:
            change = await self._repo.move_library_tag(source, new_name, keep_vr=True, keep_rules=False)
        except Exception as e:
            logger.warning("tag translate leftover move failed", old=source, new=new_name, error=str(e))
            return item(Status.FAILED, f"改名出错: {e}"), set()
        if change is None:
            return item(Status.SKIPPED, "库里没有可改的标签"), set()
        # 库里改好之后才写译名表: 改名出错时不留下「表里有、库里没改」的行, 重跑仍会把它当候选.
        await self._repo.add_tag_translation(source, translated, target)
        pairs = [(r.old, r.new) for r in change.renames if r.old != r.new]
        for metadata_id in change.metadata_ids:
            queued = pending.setdefault(metadata_id, [])
            queued.extend(pair for pair in pairs if pair not in queued)
        await follow_tag_translations(self._repo, FacetKind.TAG, change, mark_manual=False)
        return item(Status.CHANGED, did_merge=merged), set(change.metadata_ids)
