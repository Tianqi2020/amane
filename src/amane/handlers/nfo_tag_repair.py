"""补救旧 NFO 导入的标签: 去掉生成型标签, 拆开拼坏的 ``X·4P``, 删掉随之空出的标签实体, 并同步 NFO.

判定与 ``parsing/generated_tags.py`` 同一口径 (导入旧 NFO 时用的就是它); 不联网、不调大模型、不看标签翻译设置,
可重复执行. 每批影片先提交 NFO 同步任务再改库: 同步任务建不出来时库里没改, 重跑能一并做完; 改库中途失败时
已改的不再动, 没改的接着改. 拆出的名字按标签治理规则处理 (屏蔽的不写, 别名的写目标名).
"""

from collections import defaultdict
from collections.abc import Sequence
from enum import StrEnum

import structlog

from ..config import HotSettings, NfoConfig
from ..db.facet_rules import RulesBySource
from ..db.models import FacetKind, FacetRuleAction, TaskType
from ..db.repo_types import FacetDedupEntity, FacetRename, MetadataFacetChange, TagFilmRaw
from ..db.repos import TagReviewCandidates
from ..db.repository import Repository
from ..parsing.generated_tags import (
    GLUED_PART_TAG,
    NfoTagRules,
    clean_imported_tags,
    is_generated_tag,
    is_promo_tag,
    number_prefixes,
    split_glued_tag,
)
from ..utils.name_key import match_key
from .models import NfoFieldSyncPayload, NfoTagRepairPayload, NfoTagRepairResult
from .protocol import TaskHandler, TaskResult

logger = structlog.get_logger()

__all__ = ["NfoTagRepairHandler"]

_BATCH = 500


class _Kind(StrEnum):
    MARK = "mark"
    PREFIX = "prefix"
    PROMO = "promo"


class NfoTagRepairHandler(TaskHandler[NfoTagRepairPayload, NfoTagRepairResult]):
    def __init__(self, repo: Repository, hot: HotSettings) -> None:
        super().__init__(payload_t=NfoTagRepairPayload, result_t=NfoTagRepairResult)
        self._repo = repo
        self._hot = hot

    async def handle(self, payload: NfoTagRepairPayload) -> TaskResult[NfoTagRepairResult]:
        result = NfoTagRepairResult()
        rule_sets: list[NfoTagRules] = [self._hot.nfo.tags, NfoConfig().tags]
        entities = await self._repo.list_facet_dedup_entities(FacetKind.TAG)
        glued = {e.name: split_glued_tag(e.name) for e in entities}
        known = {e.match_key for e in entities if e.match_key and glued[e.name] is None}
        splits: dict[str, list[str]] = {}
        for entity in entities:
            if glued[entity.name] is None:
                continue
            parts = split_glued_tag(entity.name)
            if parts is None or not (match_key(parts[0]) in known or is_generated_tag(parts[0], rule_sets)):
                result.glued_unknown_skipped += 1
                logger.warning("glued tag has no known head, skipped", tag=entity.name)
            else:
                # 拆出的部分再判一次生成型 (``中文字幕·4P``), 是的话不写回.
                splits[entity.name] = [part for part in parts if not is_generated_tag(part, rule_sets)]
        static = {e.name: kind for e in entities if (kind := self._static_kind(e.name, rule_sets)) is not None}
        # 番号前缀按片判断: 候选是纯字母数字的标签 (``116SHN``), 逐片与该片番号比对.
        prefix_like = {e.name for e in entities if e.name.isascii() and e.name.isalnum() and e.name not in static}
        names = {*static, *splits, *prefix_like}
        films = await self._repo.list_tag_films_by_keys({match_key(name) for name in names})
        resolve = _Resolver(entities)
        rules = await self._tag_rules({resolve(part) for parts in splits.values() for part in parts})
        govern = _Govern(rules)

        # (fork) 整库按现值重算, 上次挡下的作废
        await self._repo.clear_locked_skips(FacetKind.TAG, TaskType.NFO_TAG_REPAIR.value)
        pending = sorted(films, key=lambda f: f.metadata_id)
        replaced: set[str] = set()
        for start in range(0, len(pending), _BATCH):
            await self.report_progress(start, len(pending), "清理标签")
            replaced |= await self._repair_batch(
                result, pending[start : start + _BATCH], static, splits, resolve, govern
            )

        generated_rows = [
            row.id
            for row in await self._repo.list_auto_tag_translations()
            if is_generated_tag(row.source, rule_sets) or is_promo_tag(row.source)
        ]
        result.translations_deleted = await self._repo.delete_tag_translations(generated_rows)
        await self._repo.delete_unlinked_tags(sorted(replaced))
        remaining = {e.name for e in await self._repo.list_facet_dedup_entities(FacetKind.TAG)}
        result.tags_deleted = len({name for name in replaced if name not in remaining})
        result.reviews_cleaned = await self._clean_review_candidates(rule_sets)
        await self.report_progress(len(pending), len(pending), "完成")
        return TaskResult(success=True, result=result)

    async def _tag_rules(self, names: set[str]) -> RulesBySource:
        """拆出会写入的名字的标签治理规则."""
        rules = await self._repo.load_rules_for_names({FacetKind.TAG: sorted({*names, GLUED_PART_TAG})})
        return rules.get(FacetKind.TAG, {})

    async def _clean_review_candidates(self, rule_sets: Sequence[NfoTagRules]) -> int:
        """标签字段审核记录里存的两边候选值同口径清洗, 免得改判或重试时把脏标签写回."""
        updates: list[TagReviewCandidates] = []
        for row in await self._repo.list_tag_review_candidates():
            nfo = clean_imported_tags(row.nfo_value, rule_sets, row.number) if row.nfo_value is not None else None
            online = (
                clean_imported_tags(row.online_value, rule_sets, row.number) if row.online_value is not None else None
            )
            if nfo != row.nfo_value or online != row.online_value:
                updates.append(TagReviewCandidates(row.id, row.number, nfo, online))
        return await self._repo.set_tag_review_candidates(updates) if updates else 0

    @staticmethod
    def _static_kind(name: str, rule_sets: Sequence[NfoTagRules]) -> _Kind | None:
        """不依赖番号的判定: 促销, 或文件属性标记与「名: 值」伪标签."""
        if is_promo_tag(name):
            return _Kind.PROMO
        if is_generated_tag(name, rule_sets):
            return _Kind.MARK
        return None

    async def _repair_batch(
        self,
        result: NfoTagRepairResult,
        films: list[TagFilmRaw],
        static: dict[str, _Kind],
        splits: dict[str, list[str]],
        resolve: _Resolver,
        govern: _Govern,
    ) -> set[str]:
        """改一批影片, 返回这批真正换掉的标签名."""
        changes: list[MetadataFacetChange] = []
        plans: dict[int, _Plan] = {}
        for film in films:
            plan = _plan_film(film, static, splits, resolve, govern)
            if plan is not None:
                changes.append(MetadataFacetChange(metadata_id=film.metadata_id, before=plan.tags, after=film.tags))
                plans[film.metadata_id] = plan
        groups: dict[tuple[tuple[str, str, tuple[str, ...]], ...], list[int]] = defaultdict(list)
        for metadata_id, plan in plans.items():
            if plan.renames:
                groups[tuple(plan.renames)].append(metadata_id)
        # 先建同步任务再改库: 建任务失败时库没改, 重跑不会丢同步; 改库失败时多出的同步只是把 NFO 先改成同样的结果.
        if self._hot.facet_dedup.sync_nfo:
            # (fork) 锁住标签的片库里不改, NFO 也不许改 (A-18).
            locked = await self._repo.user_locked_films(FacetKind.TAG, list(plans))
            for key, group in groups.items():
                metadata_ids = [mid for mid in group if mid not in locked]
                if not metadata_ids:
                    continue
                renames = [
                    FacetRename(kind=FacetKind.TAG, old=old, new=new, extra=list(extra)) for old, new, extra in key
                ]
                sync = NfoFieldSyncPayload(renames=renames, metadata_ids=metadata_ids)
                await self._repo.create_task(TaskType.NFO_FIELD_SYNC, sync, priority=-1)
                result.nfo_sync_tasks += 1
        replaced: set[str] = set()
        before = {film.metadata_id: film.tags for film in films}
        skipped: set[int] = set()
        applied = await self._repo.set_film_tags(
            changes,
            source=TaskType.NFO_TAG_REPAIR.value,
            nfo_renames={
                metadata_id: [
                    FacetRename(kind=FacetKind.TAG, old=old, new=new, extra=list(extra))
                    for old, new, extra in plan.renames
                ]
                for metadata_id, plan in plans.items()
            },
            skipped=skipped,
        )
        result.locked_skipped += len(skipped)
        for change in applied:
            plan = plans[change.metadata_id]
            result.films_changed += 1
            result.marks_removed += plan.counts[_Kind.MARK]
            result.prefixes_removed += plan.counts[_Kind.PREFIX]
            result.promos_removed += plan.counts[_Kind.PROMO]
            result.glued_split += plan.glued
            result.glued_blocked += plan.blocked
            replaced.update(set(before[change.metadata_id]) - set(plan.tags))
        return replaced


class _Plan:
    def __init__(self, tags: list[str]) -> None:
        self.tags = tags
        self.counts: dict[_Kind, int] = dict.fromkeys(_Kind, 0)
        self.glued = 0
        self.blocked = 0
        self.renames: list[tuple[str, str, tuple[str, ...]]] = []
        """要同步进 NFO 的改动 (旧名, 新名, 其余名字); 文件属性标记由「更新文件标记」管, 不在其中."""


class _Resolver:
    """拆出的名字落到库里已有的同比对键标签上 (影片数最多的), 没有才用原写法."""

    def __init__(self, entities: Sequence[FacetDedupEntity]) -> None:
        by_key: dict[str, list[FacetDedupEntity]] = defaultdict(list)
        for entity in entities:
            if entity.match_key and split_glued_tag(entity.name) is None:
                by_key[entity.match_key].append(entity)
        self._by_key = by_key

    def __call__(self, name: str) -> str:
        group = self._by_key.get(match_key(name))
        if not group:
            return name
        if any(e.name == name for e in group):
            return name
        return min(group, key=lambda e: (-e.count, e.id)).name


class _Govern:
    """拆出的名字过标签治理规则: 屏蔽的不写 (``None``), 别名的写目标名."""

    def __init__(self, rules: RulesBySource) -> None:
        self._rules = rules

    def __call__(self, name: str) -> str | None:
        rule = self._rules.get(name)
        if rule is None:
            return name
        if rule.action is FacetRuleAction.BLOCK:
            return None
        if rule.action is FacetRuleAction.ALIAS and rule.target_name:
            return rule.target_name
        return name


def _plan_film(
    film: TagFilmRaw, static: dict[str, _Kind], splits: dict[str, list[str]], resolve: _Resolver, govern: _Govern
) -> _Plan | None:
    prefixes = number_prefixes(film.number)
    kept: list[str] = []
    plan = _Plan(kept)
    for tag in film.tags:
        kind = static.get(tag)
        if kind is None and tag.strip().casefold() in prefixes:
            kind = _Kind.PREFIX
        if kind is not None:
            plan.counts[kind] += 1
            if kind is not _Kind.MARK:
                plan.renames.append((tag, "", ()))
            continue
        parts = splits.get(tag)
        if parts is None:
            kept.append(tag)
            continue
        written = [govern(resolve(part)) for part in parts]
        plan.blocked += written.count(None)
        names = [name for name in written if name is not None]
        kept.extend(names)
        plan.glued += 1
        plan.renames.append((tag, names[0] if names else "", tuple(names[1:])))
    plan.tags = list(dict.fromkeys(kept))
    return plan if plan.tags != film.tags else None
