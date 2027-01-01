"""翻译库里还含假名、译名表里没有对应条目的标签, 不重刮.

翻译走刮削同一个 ``TagTranslator`` (查表优先、同一个提示词与译名清洗规则, 见 ``handlers/tag_translation.py``);
译名可用 (不含假名) 才写译名表 (非手动) 并把库里的标签改名 / 并入已有标签, 改名与译名表跟随复用补救任务那一套
(``move_library_tag``, 改库、写译名表与跟随同一事务), 改名后按 ``facet_dedup.sync_nfo`` 提交 NFO 同步.
改库前先做数据库在线备份; 备份不成功就什么也不改. ``dry_run`` 只翻译出清单, 不写表、不改库、不备份.
译名表里已有的行 (含用户手改的 ``manual`` 行) 不是候选, 永远不会被覆盖.

不送翻译的标签: 没有影片的; 促销活动名、拼接坏的标签与文件属性类 (``noise_reason``), 它们不是影片类型.
新名按比对键并入库里已有的无假名标签 (写法取 ``canonical_tag_name``), 不另起一种写法.
"""

import asyncio
import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import structlog

from ..config import HotSettings, NfoConfig
from ..db.facet_rules import resolve_name
from ..db.models import FacetKind, TaskType
from ..db.repo_types import FacetChange, FacetDedupEntity, MetadataFacetChange
from ..db.repository import Repository
from ..db.sqlite_migrate import BACKUP_DIRNAME, backup_sqlite_database
from ..enums import Language, MetadataField
from ..llm.protocol import Translator
from ..parsing import is_protected_vr_spelling
from ..parsing.generated_tags import NfoTagRules, is_generated_tag, is_promo_tag, split_glued_tag
from ..parsing.genre_canon import Outcome
from ..utils.glyphs import is_chinese_target, to_target_glyphs
from ..utils.language import has_kana, tag_needs_translation
from ..utils.name_key import match_key
from .genre_canon import GenreCanonService
from .models import (
    TagTranslateLeftoverItem,
    TagTranslateLeftoverPayload,
    TagTranslateLeftoverResult,
    TagTranslateLeftoverStatus,
)
from .nfo_follow import mark_nfo_stale
from .protocol import TaskHandler, TaskResult
from .tag_translation import TagTranslator, submit_rename_sync
from .tag_translation_repair import canonical_tag_name

logger = structlog.get_logger()

__all__ = ["TagTranslateLeftoverHandler", "noise_reason"]

_BACKUP_KEEP = 5
_DB_FILENAME = "amane.db"
Status = TagTranslateLeftoverStatus

# 促销活动名、拼接坏的标签与文件属性类标签的粗判 (比 Q49 的 ``parsing/generated_tags.py`` 宽: 裸 ``OFF``、★、``だけのおまけ`` 等
# 也不送翻译); ``noise_reason`` 另外并上 Q49 的判定, 所以 Q49 认的生成型标签一定不会被送去翻译.
_PROMO_RE = re.compile(
    r"[%％]|\bOFF\b|オフ(?!ィ)|セール(?!ス)|キャンペーン(?!ガール)|第\s*[0-9０-９]+\s*弾|[★☆]|[·・･•‧∙]\s*4P$|だけのおまけ|感謝祭",  # (fork) 感謝祭
    re.IGNORECASE,
)
_ATTRIBUTE_RE = re.compile(r"blu[\s-]?ray|ブルーレイ|ハイビジョン|\bFHD\b|\bUHD\b|\b[2468]K\b|\d+\s*fps", re.IGNORECASE)
REASON_PROMO = "疑似促销或拼接"
REASON_ATTRIBUTE = "属性类"


def noise_reason(name: str, rule_sets: Sequence[NfoTagRules] = ()) -> str | None:
    """标签是促销活动名 / 拼接坏的标签, 或文件属性类, 不是影片类型: 返回原因; 否则 ``None``.

    本模块的粗判之外, 还认旧 NFO 导入的生成型标签 (``parsing/generated_tags.py``: 按 ``rule_sets`` 的写法模板、
    「名: 值」伪标签、促销、拼坏的 ``X·4P``), 它们由 ``NFO_TAG_REPAIR`` 丢弃, 不该花翻译.
    """
    if _PROMO_RE.search(name) or is_promo_tag(name) or split_glued_tag(name) is not None:
        return REASON_PROMO
    if is_generated_tag(name, rule_sets):
        return REASON_ATTRIBUTE
    if _ATTRIBUTE_RE.search(name):
        return REASON_ATTRIBUTE
    return None


@dataclass
class _Planned:
    entities: list[FacetDedupEntity]
    translated: str
    new_name: str
    merged: bool

    @property
    def source(self) -> str:
        return self.entities[0].name

    @property
    def films(self) -> int:
        return sum(e.count for e in self.entities)


@dataclass
class _Canonical:
    """已按类别表判定的标签: 换成规范名 (``name``), 或按属性丢弃 (``name`` 为空); 不翻译、不写译名表、不建 NFO 同步."""

    entities: list[FacetDedupEntity]
    name: str | None

    @property
    def source(self) -> str:
        return self.entities[0].name

    @property
    def films(self) -> int:
        return sum(e.count for e in self.entities)


@dataclass
class _Applied:
    pending: dict[int, list[tuple[str, str]]] = field(default_factory=dict)
    metadata_ids: set[int] = field(default_factory=set)
    locked: set[int] = field(default_factory=set)
    """(fork) 用户锁住标签而没改的影片."""

    def add(self, change: FacetChange, *, sync: bool = True) -> None:
        """登记一次库内改名; ``sync`` 为假 (类别表收敛的改名) 时只计影片数, 不攒 NFO 同步."""
        pairs = [(r.old, r.new) for r in change.renames if r.old != r.new]
        for metadata_id in change.metadata_ids:
            self.metadata_ids.add(metadata_id)
            if sync:
                queued = self.pending.setdefault(metadata_id, [])
                queued.extend(pair for pair in pairs if pair not in queued)


class TagTranslateLeftoverHandler(TaskHandler[TagTranslateLeftoverPayload, TagTranslateLeftoverResult]):
    def __init__(
        self, repo: Repository, hot: HotSettings, translator: Translator | None, *, data_dir: Path | None = None
    ) -> None:
        super().__init__(payload_t=TagTranslateLeftoverPayload, result_t=TagTranslateLeftoverResult)
        self._repo = repo
        self._hot = hot
        self._translator = translator
        self._data_dir = data_dir
        self._rule_sets: list[NfoTagRules] = [hot.nfo.tags, NfoConfig().tags]

    async def handle(self, payload: TagTranslateLeftoverPayload) -> TaskResult[TagTranslateLeftoverResult]:
        target = self._hot.scraping.field_language.get(MetadataField.TAGS)
        if target is None or MetadataField.TAGS not in self._hot.llm.translate_fields:
            return TaskResult(
                success=False, error="标签翻译未开启 (llm.translate_fields 不含标签, 或没有设置标签的目标语言)"
            )
        if self._translator is None:
            return TaskResult(success=False, error="翻译器不可用: 大模型翻译未启用或没有配置密钥")

        result = TagTranslateLeftoverResult(
            dry_run=payload.dry_run, nfo_sync_disabled=not self._hot.facet_dedup.sync_nfo
        )
        await self.report_progress(0, 4, "找出需要翻译的标签")
        entities = await self._repo.list_facet_dedup_entities(FacetKind.TAG)
        groups = await self._candidates(entities, target)
        result.candidates = len(groups)
        if not groups:
            return TaskResult(success=True, result=result)

        # 先问类别表: 已映射 / 属性 / 表外分类的直接用规范名或丢弃, 待审的跳过, 都不送翻译.
        service = GenreCanonService(self._repo, target, self._rule_sets, record_unknown=False)
        canonical: list[_Canonical] = []
        to_translate: dict[str, list[FacetDedupEntity]] = {}
        for key, members in groups.items():
            decision = await service.decision(members[0].name)
            if decision.outcome in (Outcome.MAPPED, Outcome.KEPT, Outcome.ATTR):
                canonical.append(_Canonical(members, decision.name))
                continue
            if decision.outcome is Outcome.REVIEW:
                result.items.append(
                    TagTranslateLeftoverItem(
                        source=members[0].name,
                        films=sum(e.count for e in members),
                        status=Status.SKIPPED,
                        reason="待审: 先在类别表页判定",
                    )
                )
                continue
            reason = noise_reason(members[0].name, self._rule_sets)
            if reason is None:
                to_translate[key] = members
            else:
                result.items.append(
                    TagTranslateLeftoverItem(
                        source=members[0].name,
                        films=sum(e.count for e in members),
                        status=Status.SKIPPED,
                        reason=reason,
                    )
                )
        resolved: dict[str, str | None] = {}
        if to_translate:
            await self.report_progress(1, 4, f"翻译 {len(to_translate)} 个标签")
            translator = TagTranslator(self._repo, self._translator, persist=False)
            resolved = await translator.resolve([m[0].name for m in to_translate.values()], target, use_cache=True)

        # 译名已有类别映射的 (译成了某个类别的显示名等) 也改用规范名, 不再另写译名表.
        for key in list(to_translate):
            translated = resolved.get(key)
            if translated is None:
                continue
            decision = await service.decision(self._glyph(translated, target))
            if decision.outcome in (Outcome.MAPPED, Outcome.KEPT, Outcome.ATTR):
                canonical.append(_Canonical(to_translate.pop(key), decision.name))
                resolved.pop(key)

        plan = await self._plan(to_translate, resolved, entities, target, result)

        if payload.dry_run:
            for item in canonical:
                result.items.append(self._canonical_item(item, Status.PLANNED))
            for planned in plan:
                result.items.append(self._item(planned, Status.PLANNED))
            self._tally(result)
            return TaskResult(success=True, result=result)

        if plan or canonical:
            backup = await self._backup()
            if backup is None:
                return TaskResult(success=False, error="数据库备份失败 (或没有数据目录), 未改动任何东西")
            result.backup = str(backup)
        await self.report_progress(2, 4, "写译名表并改库里的标签")
        applied = _Applied()
        try:
            for item in canonical:
                result.items.append(await self._apply_canonical(item, applied))
            for planned in plan:
                result.items.append(await self._apply(planned, target, applied))
        finally:
            # 中途失败也要把已经改成的同步提交掉.
            await self.report_progress(3, 4, "提交 NFO 同步")
            result.nfo_sync_tasks = await submit_rename_sync(self._repo, self._hot, applied.pending)
        result.tags_changed = sum(1 for i in result.items if i.status is Status.CHANGED)
        # 没排同步的改动 (类别表收敛、丢弃) 只标「需要重写」
        await mark_nfo_stale(self._repo, applied.metadata_ids - set(applied.pending))
        result.metadata_affected = len(applied.metadata_ids)
        result.locked_skipped = len(applied.locked)
        self._tally(result)
        await self.report_progress(4, 4, "完成")
        return TaskResult(success=True, result=result)

    async def _candidates(
        self, entities: Sequence[FacetDedupEntity], target: Language
    ) -> dict[str, list[FacetDedupEntity]]:
        """比对键 → 库里有影片、含假名、需要翻译、译名表里没有条目的标签 (按影片数从多到少, 同键写法归一组)."""
        table = await self._repo.tag_translation_map(target)
        groups: dict[str, list[FacetDedupEntity]] = defaultdict(list)
        for entity in sorted(entities, key=lambda e: (-e.count, e.id)):
            name = entity.name
            if entity.count <= 0 or not has_kana(name) or is_protected_vr_spelling(name):
                continue
            if not tag_needs_translation(name.strip(), target):
                continue
            key = match_key(name)
            if key in table:
                continue
            groups[key].append(entity)
        return dict(sorted(groups.items(), key=lambda kv: (-sum(e.count for e in kv[1]), kv[0])))

    async def _plan(
        self,
        groups: dict[str, list[FacetDedupEntity]],
        resolved: dict[str, str | None],
        entities: Sequence[FacetDedupEntity],
        target: Language,
        result: TagTranslateLeftoverResult,
    ) -> list[_Planned]:
        """把译名落成「库里用的名字」: 同键已有无假名标签就用它的写法; 新名被屏蔽 / 别名规则改走的跳过."""
        by_key: dict[str, list[FacetDedupEntity]] = defaultdict(list)
        for entity in entities:
            if not has_kana(entity.name):
                by_key[entity.match_key].append(entity)
        plan: list[_Planned] = []
        serial = 0
        for key, members in groups.items():
            source, films = members[0].name, sum(e.count for e in members)
            translated = resolved.get(key)
            if translated is None:
                result.items.append(
                    TagTranslateLeftoverItem(source=source, films=films, status=Status.FAILED, reason="翻译失败")
                )
                continue
            if has_kana(translated):
                result.items.append(
                    TagTranslateLeftoverItem(
                        source=source, translated=translated, films=films, status=Status.SKIPPED, reason="译名仍含假名"
                    )
                )
                continue
            new_name = self._glyph(translated, target)
            existing = by_key.get(match_key(new_name))
            merged = bool(existing)
            if existing:
                new_name = canonical_tag_name(existing, target)
            skip = await self._rule_skip(new_name)
            if skip is not None:
                result.items.append(
                    TagTranslateLeftoverItem(
                        source=source, translated=translated, films=films, status=Status.SKIPPED, reason=skip
                    )
                )
                continue
            serial -= 1
            by_key[match_key(new_name)].append(
                FacetDedupEntity(id=serial, name=new_name, match_key=match_key(new_name), count=films)
            )
            plan.append(_Planned(entities=members, translated=translated, new_name=new_name, merged=merged))
        return plan

    async def _rule_skip(self, new_name: str) -> str | None:
        rules = (await self._repo.load_rules_for_names({FacetKind.TAG: [new_name]})).get(FacetKind.TAG, {})
        resolved = resolve_name(new_name, rules)
        if resolved is None:
            return f"新名被屏蔽规则命中 ({new_name})"
        if resolved != new_name:
            return f"新名会被别名规则改走 ({new_name} → {resolved})"
        return None

    @staticmethod
    def _glyph(translated: str, target: Language) -> str:
        """译名转目标字形 (与补救任务一致); 译名表里仍存翻译器给的原样."""
        return to_target_glyphs(translated, target) if is_chinese_target(target) else translated

    @staticmethod
    def _item(
        planned: _Planned, status: Status, reason: str | None = None, *, new_name: str | None = None
    ) -> TagTranslateLeftoverItem:
        return TagTranslateLeftoverItem(
            source=planned.source,
            translated=planned.translated,
            new_name=new_name or (planned.new_name if status in (Status.PLANNED, Status.CHANGED) else None),
            films=planned.films,
            merged=planned.merged and status in (Status.PLANNED, Status.CHANGED),
            status=status,
            reason=reason,
        )

    @staticmethod
    def _canonical_item(item: _Canonical, status: Status, reason: str | None = None) -> TagTranslateLeftoverItem:
        return TagTranslateLeftoverItem(
            source=item.source,
            translated=item.name,
            new_name=item.name if status in (Status.PLANNED, Status.CHANGED) else None,
            films=item.films,
            status=status,
            reason=reason or ("按类别表: 属性类丢弃" if item.name is None else "按类别表: 换成规范名"),
        )

    async def _apply_canonical(self, item: _Canonical, applied: _Applied) -> TagTranslateLeftoverItem:
        """类别表收敛的改名 / 丢弃: 只改库, 不建 NFO 同步 (整理前跑, 旧 NFO 不许改写)."""
        try:
            if item.name is None:
                locked: set[int] = set()
                dropped = await self._drop_tag([e.name for e in item.entities], locked)
                applied.metadata_ids.update(dropped)
                applied.locked.update(locked)
                if not dropped and locked:
                    return self._canonical_item(item, Status.SKIPPED, "影片的标签被用户锁住, 见「锁住未改」")
                if not dropped:
                    return self._canonical_item(item, Status.SKIPPED, "没有可改的影片 (标签已不存在)")
                return self._canonical_item(item, Status.CHANGED)
            change = await self._repo.move_library_tag(
                item.source,
                item.name,
                keep_vr=True,
                keep_rules=False,
                source=TaskType.TAG_TRANSLATE_LEFTOVER.value,
                skipped=applied.locked,
            )
        except Exception as e:
            logger.warning("tag translate leftover canonical failed", tag=item.source, error=str(e))
            return self._canonical_item(item, Status.FAILED, f"改库出错: {e}")
        if change is None:
            return self._canonical_item(item, Status.SKIPPED, "库里没有可改的标签")
        applied.add(change, sync=False)
        return self._canonical_item(item, Status.CHANGED)

    async def _drop_tag(self, names: Sequence[str], locked: set[int]) -> set[int]:
        """把这些标签从影片上摘掉; 返回改了的影片."""
        wanted = set(names)
        films = await self._repo.list_tag_films_by_keys({match_key(n) for n in names})
        changes = [
            MetadataFacetChange(
                metadata_id=film.metadata_id, before=[t for t in film.tags if t not in wanted], after=film.tags
            )
            for film in films
            if wanted & set(film.tags)
        ]
        return (
            {
                change.metadata_id
                for change in await self._repo.set_film_tags(
                    changes, source=TaskType.TAG_TRANSLATE_LEFTOVER.value, skipped=locked
                )
            }
            if changes
            else set()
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

    async def _apply(self, planned: _Planned, target: Language, applied: _Applied) -> TagTranslateLeftoverItem:
        source, new_name = planned.source, planned.new_name
        try:
            # (fork) 改库、写译名表、译名跟随同一事务: 出错时哪样都不留 (重跑仍把它当候选), 中间被杀也不会只改了库.
            change = await self._repo.move_library_tag(
                source,
                new_name,
                keep_vr=True,
                keep_rules=False,
                source=TaskType.TAG_TRANSLATE_LEFTOVER.value,
                add_translation=(source, planned.translated, target),
                follow_translations=True,
                skip_manual=True,
                writes_nfo=True,
                skipped=applied.locked,
            )
        except Exception as e:
            logger.warning("tag translate leftover move failed", old=source, new=new_name, error=str(e))
            return self._item(planned, Status.FAILED, f"改名出错: {e}")
        if change is None:
            return self._item(planned, Status.SKIPPED, "库里没有可改的标签")
        # 库里改好就先登记: 之后任何一步出错, 已改的影片仍会同步 NFO.
        applied.add(change)
        reason = None
        table_value = change.table_translation
        if table_value is not None and table_value != planned.translated:
            # 并发刮削抢先写了不同的译名: 表里的为准, 库里再改到它.
            final = self._glyph(table_value, target)
            if final != new_name:
                reason, moved = await self._follow_table(new_name, final, table_value, applied)
                if moved:
                    new_name = final
        return self._item(planned, Status.CHANGED, reason, new_name=new_name)

    async def _follow_table(self, old: str, new: str, table_value: str, applied: _Applied) -> tuple[str, bool]:
        """译名表里已有不同的译名时, 把库里刚改的名字再改到表里的那个; 返回写进结果的说明与是否改成."""
        try:
            second = await self._repo.move_library_tag(
                old,
                new,
                keep_vr=True,
                keep_rules=False,
                source=TaskType.TAG_TRANSLATE_LEFTOVER.value,
                writes_nfo=True,
                skipped=applied.locked,
            )
        except Exception as e:
            logger.warning("tag translate leftover follow table failed", old=old, new=new, error=str(e))
            return f"译名表里已有不同的译名 {table_value}, 库里未改过去: {e}", False
        if second is not None:
            applied.add(second)
        return f"译名表里已有不同的译名 {table_value}, 库里已改到它", True
