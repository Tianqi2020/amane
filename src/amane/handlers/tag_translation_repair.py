"""标签译名补救: 清掉不该进译名表的自动译名, 把库里的标签改到目标字形, 并同步 NFO.

只在标签翻译开启且目标是中文时运行. 步骤与规则见 ``docs/dev/task-system.md``; 全程不调大模型, 可重复执行.
"""

from collections import defaultdict

import structlog

from ..config import HotSettings
from ..db.models import FacetKind, TaskType
from ..db.repo_types import FacetChange, FacetDedupEntity, FacetRename
from ..db.repository import Repository
from ..enums import Language
from ..parsing import is_vr_tag
from ..utils.glyphs import to_target_glyphs
from ..utils.language import has_kana
from ..utils.name_key import match_key
from .models import NfoFieldSyncPayload, TagTranslationRepairPayload, TagTranslationRepairResult
from .protocol import TaskHandler, TaskResult
from .tag_translation import follow_tag_translations

logger = structlog.get_logger()

__all__ = ["TagTranslationRepairHandler"]

_SYNC_CHUNK = 1000


class _Run:
    def __init__(self) -> None:
        self.result = TagTranslationRepairResult()
        self.renames: list[FacetRename] = []
        self.metadata_ids: dict[int, None] = {}
        self.changed_tags: set[str] = set()

    def add(self, change: FacetChange) -> None:
        self.renames.extend(change.renames)
        self.metadata_ids.update(dict.fromkeys(change.metadata_ids))
        self.changed_tags.update(rename.old for rename in change.renames)


class TagTranslationRepairHandler(TaskHandler[TagTranslationRepairPayload, TagTranslationRepairResult]):
    def __init__(self, repo: Repository, hot: HotSettings) -> None:
        super().__init__(payload_t=TagTranslationRepairPayload, result_t=TagTranslationRepairResult)
        self._repo = repo
        self._hot = hot

    async def handle(self, payload: TagTranslationRepairPayload) -> TaskResult[TagTranslationRepairResult]:
        target = self._hot.tag_glyph_target()
        if target is None:
            return TaskResult(success=False, error="标签翻译未开启, 或标签的目标语言不是中文")
        run = _Run()
        await self.report_progress(0, 5, "清理译名表")
        repaired = await self._repo.delete_mechanical_tag_translations(target)
        run.result.translations_deleted = len(repaired.deleted)
        run.result.alias_rules_deleted = repaired.deleted_rules

        await self.report_progress(1, 5, "改回被误译的标签")
        await self._revert_wrong_translations(run, target, repaired.deleted)
        await self.report_progress(2, 5, "标签改到目标字形")
        await self._normalize(run, target)
        await self.report_progress(3, 5, "合并同键标签")
        await self._merge_same_key(run, target)

        await self.report_progress(4, 5, "提交 NFO 同步")
        run.result.tags_changed = len(run.changed_tags)
        run.result.metadata_affected = len(run.metadata_ids)
        run.result.nfo_sync_tasks = await self._queue_sync(run)
        await self.report_progress(5, 5, "完成")
        return TaskResult(success=True, result=run.result)

    async def _move(self, run: _Run, old: str, new: str) -> None:
        change = await self._repo.move_library_tag(old, new)
        if change is None:
            return
        run.add(change)
        await follow_tag_translations(self._repo, FacetKind.TAG, change, mark_manual=False)

    async def _revert_wrong_translations(self, run: _Run, target: Language, deleted: list[tuple[str, str]]) -> None:
        """被删译名行的译名在库里还有标签时, 改回原文的目标字形."""
        sources: dict[str, set[str]] = defaultdict(set)
        for source, translated in deleted:
            glyph = to_target_glyphs(source, target)
            if match_key(translated) != match_key(glyph) and translated != glyph:
                sources[translated].add(glyph)
        still_defined = {match_key(name) for name in (await self._repo.tag_translation_map(target)).values()}
        present: dict[str, list[str]] = defaultdict(list)
        for entity in await self._repo.list_facet_dedup_entities(FacetKind.TAG):
            present[entity.match_key].append(entity.name)
        for translated, glyphs in sorted(sources.items()):
            key = match_key(translated)
            if key not in present or key in still_defined:
                # 译名还是别的原文的译名 (如假名标签的正确译名), 不改.
                continue
            if len(glyphs) != 1:
                run.result.ambiguous_skipped += 1
                logger.warning("tag translation revert is ambiguous", translated=translated, sources=sorted(glyphs))
                continue
            await self._move(run, present[key][0], next(iter(glyphs)))

    @staticmethod
    def _desired(name: str, target: Language, table: dict[str, str]) -> str:
        if is_vr_tag(name):
            return name
        if has_kana(name):
            return table.get(match_key(name), name)
        return to_target_glyphs(name, target)

    async def _normalize(self, run: _Run, target: Language) -> None:
        """纯汉字标签转成目标字形, 含假名的标签按译名表改名 (查不到的不动)."""
        table = await self._repo.tag_translation_map(target)
        for entity in sorted(await self._repo.list_facet_dedup_entities(FacetKind.TAG), key=lambda e: e.id):
            wanted = self._desired(entity.name, target, table)
            if wanted != entity.name:
                await self._move(run, entity.name, wanted)

    @staticmethod
    def _canonical(group: list[FacetDedupEntity], target: Language) -> str:
        ranked = sorted(
            group,
            key=lambda e: (
                not is_vr_tag(e.name),
                to_target_glyphs(e.name, target) != e.name,
                -e.count,
                e.id,
            ),
        )
        return ranked[0].name

    async def _merge_same_key(self, run: _Run, target: Language) -> None:
        groups: dict[str, list[FacetDedupEntity]] = defaultdict(list)
        for entity in await self._repo.list_facet_dedup_entities(FacetKind.TAG):
            if entity.match_key:
                groups[entity.match_key].append(entity)
        for key in sorted(groups):
            if len(groups[key]) > 1:
                canonical = self._canonical(groups[key], target)
                await self._move(run, canonical, canonical)

    async def _queue_sync(self, run: _Run) -> int:
        if not self._hot.facet_dedup.sync_nfo or not run.renames or not run.metadata_ids:
            return 0
        # 同一个旧名可能被多次改名; 同步按「旧名到最终名」逐条应用.
        renames = list({(r.old, r.new): r for r in run.renames if r.old != r.new}.values())
        ids = list(run.metadata_ids)
        tasks = 0
        for start in range(0, len(ids), _SYNC_CHUNK):
            payload = NfoFieldSyncPayload(renames=renames, metadata_ids=ids[start : start + _SYNC_CHUNK])
            await self._repo.create_task(TaskType.NFO_FIELD_SYNC, payload, priority=-1)
            tasks += 1
        return tasks
