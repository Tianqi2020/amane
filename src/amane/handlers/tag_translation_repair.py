"""标签译名补救: 清掉不该进译名表的自动译名, 把库里的标签改到目标字形, 并同步 NFO.

只在标签翻译开启且目标是中文时运行. 步骤与规则见 ``docs/dev/task-system.md``; 全程不调大模型, 可重复执行.
"""

import asyncio
from collections import defaultdict
from collections.abc import Iterable, Sequence
from pathlib import Path

import structlog

from ..config import HotSettings
from ..db.models import FacetKind, FacetRuleOrigin, TaskType
from ..db.repo_types import FacetDedupEntity, FacetRename, MechanicalTagTranslation, MetadataFacetChange
from ..db.repository import Repository
from ..db.sqlite_migrate import BACKUP_DIRNAME, backup_sqlite_database
from ..enums import Language
from ..parsing import is_protected_vr_spelling
from ..utils.glyphs import is_target_glyph, to_target_glyphs
from ..utils.language import has_kana
from ..utils.name_key import match_key
from .models import TagTranslationRepairPayload, TagTranslationRepairResult
from .protocol import TaskHandler, TaskResult
from .tag_translation import submit_rename_sync

logger = structlog.get_logger()

__all__ = ["TagTranslationRepairHandler", "canonical_tag_name"]

_BACKUP_KEEP = 5
_DB_FILENAME = "amane.db"


def canonical_tag_name(group: Sequence[FacetDedupEntity], target: Language) -> str:
    """同键的一组标签里留哪个写法: VR 写法优先, 其次已是目标字形的, 再按影片数多、id 小."""
    ranked = sorted(
        group,
        key=lambda e: (
            not is_protected_vr_spelling(e.name),
            to_target_glyphs(e.name, target) != e.name,
            -e.count,
            e.id,
        ),
    )
    return ranked[0].name


class _Run:
    def __init__(self) -> None:
        self.result = TagTranslationRepairResult()
        self.pending: dict[int, list[tuple[str, str]]] = {}
        """影片 → 还没提交同步的改名 (旧名, 新名), 按发生顺序."""
        self.metadata_ids: dict[int, None] = {}
        self.changed_tags: set[str] = set()
        self.locked: set[int] = set()
        """(fork) 用户锁住标签而没改的影片."""

    def add(self, renames: Sequence[FacetRename], metadata_ids: Iterable[int]) -> None:
        """记下一批改名及其实际改到的影片; 同步只按「这些影片, 这些改名」成对提交."""
        pairs = [(rename.old, rename.new) for rename in renames if rename.old != rename.new]
        for metadata_id in metadata_ids:
            self.metadata_ids[metadata_id] = None
            queued = self.pending.setdefault(metadata_id, [])
            queued.extend(pair for pair in pairs if pair not in queued)
        self.changed_tags.update(old for old, _new in pairs)


class TagTranslationRepairHandler(TaskHandler[TagTranslationRepairPayload, TagTranslationRepairResult]):
    def __init__(self, repo: Repository, hot: HotSettings, *, data_dir: Path | None = None) -> None:
        super().__init__(payload_t=TagTranslationRepairPayload, result_t=TagTranslationRepairResult)
        self._repo = repo
        self._hot = hot
        self._data_dir = data_dir

    async def handle(self, payload: TagTranslationRepairPayload) -> TaskResult[TagTranslationRepairResult]:
        target = self._hot.tag_glyph_target()
        if target is None:
            return TaskResult(success=False, error="标签翻译未开启, 或标签的目标语言不是中文")
        run = _Run()
        # 要删别名规则时先备份数据库; 备份不成就什么也不改.
        rules = await self._repo.list_non_target_tag_alias_rules(target)
        for source, rule_target, origin in rules:
            if origin == FacetRuleOrigin.MANUAL:
                run.result.kept_manual_alias_rules.append(f"{source} → {rule_target}")
                logger.warning("tag repair kept manual alias rule", source=source, target=rule_target)
        if any(origin != FacetRuleOrigin.MANUAL for _source, _target, origin in rules):
            backup = await self._backup()
            if backup is None:
                return TaskResult(success=False, error="数据库备份失败 (或没有数据目录), 未改动任何东西")
            run.result.backup = str(backup)
        try:
            await self._run(run, target)
        finally:
            # 中途失败也要把已经改成的同步提交掉, 否则重跑时这些改名已不再出现.
            await self._flush_sync(run)
        run.result.tags_changed = len(run.changed_tags)
        run.result.metadata_affected = len(run.metadata_ids)
        run.result.locked_skipped = len(run.locked)
        await self.report_progress(6, 6, "完成")
        return TaskResult(success=True, result=run.result)

    async def _run(self, run: _Run, target: Language) -> None:
        # 先改库里的标签, 最后才删译名行: 中途失败重跑时, 要改回的清单仍在表里.
        await self.report_progress(0, 6, "清理别名规则")
        for source, rule_target in await self._repo.delete_non_target_tag_alias_rules(target):
            run.result.deleted_alias_rules.append(f"{source} → {rule_target}")
            logger.warning("tag repair deleted alias rule", source=source, target=rule_target)
        run.result.alias_rules_deleted = len(run.result.deleted_alias_rules)
        rows = await self._repo.list_mechanical_tag_translations()

        await self.report_progress(1, 6, "改回被误译的标签")
        await self._revert_wrong_translations(run, target, rows)
        await self._flush_sync(run)
        await self.report_progress(2, 6, "标签改到目标字形")
        await self._normalize(run, target)
        await self._flush_sync(run)
        await self.report_progress(3, 6, "合并同键标签")
        await self._merge_same_key(run, target)
        await self._flush_sync(run)

        await self.report_progress(4, 6, "同片原词与译词并存只留译词")
        await self._dedupe_films(run, target)
        await self._flush_sync(run)

        await self.report_progress(5, 6, "清理译名表")
        run.result.translations_deleted = await self._repo.delete_tag_translations([row.id for row in rows])

    async def _backup(self) -> Path | None:
        if self._data_dir is None:
            return None
        try:
            return await asyncio.to_thread(
                backup_sqlite_database,
                self._data_dir / _DB_FILENAME,
                dest_dir=self._data_dir / BACKUP_DIRNAME,
                keep=_BACKUP_KEEP,
                label="tag-repair",
            )
        except Exception:
            logger.error("tag repair backup failed", exc_info=True)
            return None

    async def _move(self, run: _Run, old: str, new: str) -> None:
        alias_target = await self._repo.tag_alias_target(new)
        if alias_target is not None and alias_target != new:
            # 新名会被别名规则改走, 改了也会被改回去.
            run.result.rule_skipped += 1
            logger.warning("tag repair move skipped by alias rule", old=old, new=new, rule_target=alias_target)
            return
        try:
            change = await self._repo.move_library_tag(
                old,
                new,
                keep_vr=True,
                keep_rules=False,
                source=TaskType.TAG_TRANSLATION_REPAIR.value,
                follow_translations=True,
                writes_nfo=True,
                skipped=run.locked,
            )
        except Exception as e:
            run.result.move_failed += 1
            logger.warning("tag repair move failed", old=old, new=new, error=str(e))
            return
        if change is None:
            return
        run.add(change.renames, change.metadata_ids)

    async def _revert_wrong_translations(
        self, run: _Run, target: Language, rows: list[MechanicalTagTranslation]
    ) -> None:
        """被误译的标签按片改回: 只动原文含被删行原文、不含其译名的影片, 且只改这些片的标签."""
        sources: dict[str, dict[str, str]] = defaultdict(dict)  # 译名 → {原文比对键: 原文的目标字形}
        for row in rows:
            glyph = to_target_glyphs(row.source, target)
            if match_key(row.translated) != match_key(glyph) and row.translated != glyph:
                sources[row.translated][match_key(row.source)] = glyph
        if not sources:
            return
        deleting = {row.id for row in rows}
        still_defined = {
            match_key(translated)
            for translation_id, translated in await self._repo.tag_translation_rows(target)
            if translation_id not in deleting
        }
        every_source = {row.source for row in rows} | {to_target_glyphs(row.source, target) for row in rows}
        wanted: dict[str, dict[str, str]] = {}
        for translated, by_key in sorted(sources.items()):
            if match_key(translated) in still_defined:
                # 译名还是别的原文的译名 (如假名标签的正确译名), 不改.
                continue
            if translated in every_source:
                # 这个写法本身就是另一个被删行的原文或其目标字形: 无法分辨哪些片是被误译的.
                run.result.ambiguous_skipped += 1
                logger.warning("tag translation revert is ambiguous", translated=translated)
                continue
            wanted[match_key(translated)] = by_key
        if not wanted:
            return
        reverted: dict[tuple[str, str], list[int]] = defaultdict(list)  # (旧名, 新名) → 影片
        values: list[MetadataFacetChange] = []
        nfo: dict[int, list[FacetRename]] = {}
        for film in await self._repo.list_tag_films_by_keys(set(wanted)):
            raw_keys = {match_key(tag) for tag in film.online_raw_tags}  # 旧 NFO 不能当判定依据
            new_tags = list(film.tags)
            renames: list[tuple[str, str]] = []
            for tag in film.tags:
                by_key = wanted.get(match_key(tag))
                if by_key is None:
                    continue
                if not raw_keys:
                    run.result.unverifiable_skipped += 1
                    continue
                if match_key(tag) in raw_keys:
                    continue  # 原文里本来就有这个写法: 正当标签
                glyphs = {glyph for key, glyph in by_key.items() if key in raw_keys}
                if len(glyphs) > 1:
                    run.result.ambiguous_skipped += 1
                    continue
                if glyphs:
                    glyph = next(iter(glyphs))
                    new_tags = [glyph if t == tag else t for t in new_tags]
                    renames.append((tag, glyph))
            if renames:
                values.append(
                    MetadataFacetChange(
                        metadata_id=film.metadata_id, before=list(dict.fromkeys(new_tags)), after=film.tags
                    )
                )
                nfo[film.metadata_id] = [FacetRename(kind=FacetKind.TAG, old=old, new=new) for old, new in renames]
                for rename in renames:
                    reverted[rename].append(film.metadata_id)
        applied = {
            change.metadata_id
            for change in await self._repo.set_film_tags(
                values, source=TaskType.TAG_TRANSLATION_REPAIR.value, nfo_renames=nfo, skipped=run.locked
            )
        }
        for (old, new), metadata_ids in sorted(reverted.items()):
            run.add(
                [FacetRename(kind=FacetKind.TAG, old=old, new=new)],
                [metadata_id for metadata_id in metadata_ids if metadata_id in applied],
            )
        run.result.films_reverted = len(applied)

    @staticmethod
    def _desired(name: str, target: Language, table: dict[str, str]) -> str:
        if is_protected_vr_spelling(name):
            return name
        if has_kana(name):
            translated = table.get(match_key(name))
            if translated is None:
                return name
            return translated if has_kana(translated) else to_target_glyphs(translated, target)
        return to_target_glyphs(name, target)

    async def _normalize(self, run: _Run, target: Language) -> None:
        """纯汉字标签转成目标字形, 含假名的标签按译名表改名 (查不到的不动).

        同键里已有目标字形的实体时, 并入 ``_canonical`` 选出的那个, 不另起一种写法.
        """
        table = await self._repo.tag_translation_map(target)
        entities = sorted(await self._repo.list_facet_dedup_entities(FacetKind.TAG), key=lambda e: e.id)
        by_key: dict[str, list[FacetDedupEntity]] = defaultdict(list)
        for entity in entities:
            by_key[entity.match_key].append(entity)
        for entity in entities:
            wanted = self._desired(entity.name, target, table)
            if wanted == entity.name:
                continue
            if not has_kana(entity.name):
                settled = [e for e in by_key[entity.match_key] if e is not entity and is_target_glyph(e.name, target)]
                if settled:
                    wanted = self._canonical(settled, target)
            if wanted != entity.name:
                await self._move(run, entity.name, wanted)

    @staticmethod
    def _canonical(group: list[FacetDedupEntity], target: Language) -> str:
        return canonical_tag_name(group, target)

    async def _merge_same_key(self, run: _Run, target: Language) -> None:
        groups: dict[str, list[FacetDedupEntity]] = defaultdict(list)
        for entity in await self._repo.list_facet_dedup_entities(FacetKind.TAG):
            if entity.match_key:
                groups[entity.match_key].append(entity)
        for key in sorted(groups):
            if len(groups[key]) > 1:
                canonical = self._canonical(groups[key], target)
                await self._move(run, canonical, canonical)

    async def _dedupe_films(self, run: _Run, target: Language) -> None:
        """同一部片里含假名的原词与译名表里它的译词并存时, 去掉原词 (台账 Q27).

        全局改名没成 (别名规则挡住、中途出错) 或影片的标签是后来并进来的, 这一步仍按片收尾; 只改影片真值, 不写别名规则.
        同键的两个写法已在上一步合并.
        """
        table = await self._repo.tag_translation_map(target)
        wanted: dict[str, str] = {}  # 原词 → 译词的目标字形
        for entity in await self._repo.list_facet_dedup_entities(FacetKind.TAG):
            translated = table.get(match_key(entity.name))
            if (
                translated is None
                or not has_kana(entity.name)
                or is_protected_vr_spelling(entity.name)
                or has_kana(translated)
            ):
                continue
            glyph = to_target_glyphs(translated, target)
            if match_key(glyph) != match_key(entity.name):
                wanted[entity.name] = glyph
        if not wanted:
            return
        values: list[MetadataFacetChange] = []
        dropped: dict[str, list[int]] = defaultdict(list)
        nfo: dict[int, list[FacetRename]] = {}
        for film in await self._repo.list_tag_films_by_keys({match_key(name) for name in wanted}):
            keys = {match_key(tag) for tag in film.tags}
            gone = [tag for tag in film.tags if tag in wanted and match_key(wanted[tag]) in keys]
            if not gone:
                continue
            values.append(
                MetadataFacetChange(
                    metadata_id=film.metadata_id, before=[t for t in film.tags if t not in gone], after=film.tags
                )
            )
            nfo[film.metadata_id] = [FacetRename(kind=FacetKind.TAG, old=tag, new=wanted[tag]) for tag in gone]
            for tag in gone:
                dropped[tag].append(film.metadata_id)
        applied = {
            change.metadata_id
            for change in await self._repo.set_film_tags(
                values, source=TaskType.TAG_TRANSLATION_REPAIR.value, nfo_renames=nfo, skipped=run.locked
            )
        }
        for tag, metadata_ids in sorted(dropped.items()):
            run.add(
                [FacetRename(kind=FacetKind.TAG, old=tag, new=wanted[tag])],
                [metadata_id for metadata_id in metadata_ids if metadata_id in applied],
            )
        run.result.films_deduped = len(applied)

    async def _flush_sync(self, run: _Run) -> None:
        """把攒下的改名提交成 NFO 同步任务, 见 ``submit_rename_sync``."""
        pending, run.pending = run.pending, {}
        run.result.nfo_sync_tasks += await submit_rename_sync(self._repo, self._hot, pending)
