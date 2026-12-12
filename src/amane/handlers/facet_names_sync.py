"""FACET_NAMES_SYNC: 片商 / 厂牌显示名映射. 同一个牌子 (r18dev 的 maker_id / label_id) 在库里只留一个名字.

算法与口径见 ``db/facet_names.py``: 一个牌子的名字集合是 {name_ja, name_en}, 显示名按设置里的顺序取
(手动加的名字 > 英文 > 日文 / 厂牌只有手动 > 日文), 其余名字各写一条单跳 alias (``origin=r18dev``, 依据记 r18dev 的表与 id、
数据包导入时间、代码版本); 认不出来或对应不唯一的保持原名, 在「未映射」清单里列出.

只改数据库: 规则整批重算 (只动 ``origin=r18dev`` 的行, 手动行一律不动, 重跑结果不变), 库里已有的影片与实体用现有的
``rename_facet_change`` / ``merge_facets_change`` 改名或合并. **不提交 NFO 同步任务、不触发整理** (未整理片在存储上的旧 NFO
不许改写, 新 NFO 由整理按库内数据写出); 路由里的 ``submit_change_sync`` 不在这里调.

测试模式: 测试模式账本只记媒体库文件系统条目与 ``MediaFile.path``, 数据库里的改名与合并从来不进账本 (用户定: 还原不退回数据库),
本任务只改数据库, 照旧不记; 每部影片的改动由第二层记录 (``lineage_write("facet_names")``) 留前后值.
真跑的顺序: 先算计划 (规则差、库里要改的实体) → 有改名 / 合并就先做数据库在线备份, 备份不成功就什么也不改 (规则表与库都不动) →
写规则 → 重新读一遍实体 (备份期间刮削可能新建了显示名的实体) → 逐个改名 / 并入 (每个改名 / 并入一个 lineage 范围).
先写规则后改名是有意的: 先改名的话 ``_upsert_alias`` 会新建手动规则. 改名撞上同名实体时改成并入; 被拒绝的计数, 有拒绝任务标为失败.
自动规则要删得太多 (r18dev 读到 0 行, 或要删超过 20% 且超过 50 条) 时拒绝执行, 一条规则也不动.
"""

import asyncio
from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import structlog

from ..build_info import code_version
from ..config import DB_FILENAME, FacetNamesConfig, HotSettings
from ..crawlers.r18dev import R18Database
from ..crawlers.r18dev.names import load_brand_rows
from ..db.facet_names import (
    R18_TABLES,
    NamePlan,
    NameSource,
    RuleDiff,
    UnmappedReason,
    classify_library_names,
    diff_rules,
    plan_names,
)
from ..db.models import FacetKind, TaskType
from ..db.repository import Repository
from ..db.sqlite_migrate import BACKUP_DIRNAME, backup_sqlite_database
from ..lineage.guard import lineage_write
from .hot_source import HotSource
from .models import (
    FACET_NAMES_SAMPLE_LIMIT,
    FacetNamesChange,
    FacetNamesKindOutcome,
    FacetNamesManualBrand,
    FacetNamesMultiple,
    FacetNamesRejected,
    FacetNamesRemovedTarget,
    FacetNamesSyncPayload,
    FacetNamesSyncResult,
)
from .protocol import FollowupTask, TaskHandler, TaskResult

logger = structlog.get_logger()

__all__ = ["FacetNamesSyncHandler", "facet_names_followup", "unmapped_names"]

NAME_KINDS = (FacetKind.STUDIO, FacetKind.PUBLISHER)
_BACKUP_KEEP = 5
_BACKUP_SUBDIR = "facet-names"
"""同步的备份放 ``backups/facet-names/``, 与孤儿清理等放在 ``backups/`` 里的备份分开轮换 (保留最近 5 份各自算)."""
REFUSE_REMOVED_RATIO = 0.2
REFUSE_REMOVED_MIN = 50
"""要删的自动规则超过现有的 20% 且超过 50 条时拒绝执行 (r18dev 数据包被换成不完整的表时不会整批清掉规则)."""
STATE_FILENAME = "r18_import.json"
"""r18dev 导入器记已导入版本的文件 (``handlers/r18_import.py``); 它的修改时间就是数据包的导入时间."""


def orders(config: FacetNamesConfig) -> dict[FacetKind, list[NameSource]]:
    return {
        FacetKind.STUDIO: [NameSource(s) for s in config.studio_order],
        FacetKind.PUBLISHER: [NameSource(s) for s in config.publisher_order],
    }


def facet_names_followup() -> FollowupTask:
    """r18dev 导入成功后接着跑的同步任务."""
    return FollowupTask(
        key="facet_names_sync",
        task_type=TaskType.FACET_NAMES_SYNC,
        payload=FacetNamesSyncPayload().model_dump(mode="json"),
    )


def imported_at(state_dir: Path | None) -> str | None:
    """数据包的导入时间: 导入器写已导入版本的状态文件的修改时间; 没有这个文件为 ``None``."""
    if state_dir is None:
        return None
    try:
        stamp = (state_dir / STATE_FILENAME).stat().st_mtime
    except OSError:
        return None
    return datetime.fromtimestamp(stamp, UTC).isoformat(timespec="seconds")


@dataclass
class _Op:
    """库里一组要并成同一个显示名的实体."""

    target: str
    sources: list[tuple[str, int, int]] = field(default_factory=list)
    """(旧名, 实体 id, 影片数)."""
    target_entity: int | None = None


async def _plan_kind(
    repo: Repository, db: R18Database, kind: FacetKind, order: list[NameSource], exclude: Collection[str] = ()
) -> NamePlan:
    rows = await load_brand_rows(db, kind)
    # 候选名 = 库里在用的名字 ∪ 实体表里的名字 (含没有影片的孤儿实体) ∪ 已有自动规则的来源名 (实体消失后规则也不会被删, 重跑结果不变).
    extra = {
        *await repo.in_use_scalar_names(kind),
        *await repo.scalar_entity_counts(kind),
        *await repo.list_auto_rules(kind),
    }
    return plan_names(kind, rows, order, await repo.list_manual_rules(kind), extra_names=extra, exclude=exclude)


def _evidence(kind: FacetKind, ids: tuple[int, ...], *, stamp: str | None, version: str) -> dict[str, object]:
    return {
        "source": "r18dev",
        "table": R18_TABLES[kind],
        "ids": list(ids),
        "imported_at": stamp,
        "code_version": version,
    }


def _desired(plan: NamePlan, *, stamp: str | None, version: str) -> dict[str, tuple[str, dict[str, object]]]:
    return {
        name: (rule.target, _evidence(plan.kind, rule.ids, stamp=stamp, version=version))
        for name, rule in plan.rules.items()
    }


def _entity_ops(plan: NamePlan, entities: Mapping[str, tuple[int, int]]) -> list[_Op]:
    """库里有哪些实体要改名或并入显示名. 规则的来源名在库里有实体的才算; 显示名有实体就并入它, 否则影片最多的先改名."""
    by_target: dict[str, _Op] = {}
    for name, rule in sorted(plan.rules.items()):
        found = entities.get(name)
        if found is None:
            continue
        op = by_target.setdefault(rule.target, _Op(target=rule.target))
        op.sources.append((name, found[0], found[1]))
    for op in by_target.values():
        existing = entities.get(op.target)
        op.target_entity = existing[0] if existing else None
        op.sources.sort(key=lambda s: (-s[2], s[1]))
    return sorted(by_target.values(), key=lambda o: o.target)


def _changes(ops: list[_Op]) -> list[FacetNamesChange]:
    out: list[FacetNamesChange] = []
    for op in ops:
        for index, (name, _entity_id, films) in enumerate(op.sources):
            renames = op.target_entity is None and index == 0
            out.append(FacetNamesChange(old=name, new=op.target, films=films, action="rename" if renames else "merge"))
    return out


async def unmapped_names(
    repo: Repository, db: R18Database, kind: FacetKind, order: list[NameSource], exclude: Collection[str] = ()
) -> list[tuple[str, int, UnmappedReason]]:
    """库里在用的名字里 r18dev 没有对应或对应不唯一的: (名字, 影片数, 原因), 影片多的在前."""
    plan = await _plan_kind(repo, db, kind, order, exclude)
    in_use = await repo.in_use_scalar_names(kind)
    reasons = classify_library_names(plan, in_use, await repo.list_manual_rules(kind))
    return sorted(((n, in_use[n], r) for n, r in reasons.items()), key=lambda x: (-x[1], x[0]))


def excludes(config: FacetNamesConfig) -> dict[FacetKind, list[str]]:
    return {FacetKind.STUDIO: list(config.exclude.studio), FacetKind.PUBLISHER: list(config.exclude.publisher)}


def refusal(kind: FacetKind, rows_read: int, existing: int, removed: int) -> str | None:
    """要删自动规则但数据不可信时的拒绝原因; 没有要删的规则就不拒绝."""
    if removed == 0:
        return None
    if rows_read == 0:
        return f"{kind}: r18dev 读到 0 行, 却要删 {removed} 条自动规则, 拒绝执行 (数据包为空或表被清空?)"
    if removed > REFUSE_REMOVED_MIN and removed > existing * REFUSE_REMOVED_RATIO:
        return (
            f"{kind}: 要删 {removed} 条自动规则 (现有 {existing} 条), 超过 {int(REFUSE_REMOVED_RATIO * 100)}% 且超过"
            f" {REFUSE_REMOVED_MIN} 条, 拒绝执行 (r18dev 数据包不完整?); 确认无误后请先在 r18dev 里补全数据"
        )
    return None


class FacetNamesSyncHandler(TaskHandler[FacetNamesSyncPayload, FacetNamesSyncResult]):
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        *,
        r18_db: R18Database | None,
        state_dir: Path | None = None,
        hot_source: HotSource | None = None,
    ) -> None:
        super().__init__(payload_t=FacetNamesSyncPayload, result_t=FacetNamesSyncResult)
        self._repo = repo
        self._hot = hot
        self._r18_db = r18_db
        self._state_dir = state_dir
        self._hot_source = hot_source

    async def handle(self, payload: FacetNamesSyncPayload) -> TaskResult[FacetNamesSyncResult]:
        hot = self._hot_source.hot() if self._hot_source is not None else self._hot
        result = FacetNamesSyncResult(dry_run=payload.dry_run)
        if not hot.facet_names.enabled:
            logger.info("facet names sync skipped: facet_names.enabled is off")
            result.skipped = "disabled"
            return TaskResult(success=True, result=result)
        if self._r18_db is None:
            logger.info("facet names sync skipped: r18dev is not configured")
            result.skipped = "r18_unavailable"
            return TaskResult(success=True, result=result)

        stamp, version = imported_at(self._state_dir), code_version()
        order_of = orders(hot.facet_names)
        exclude_of = excludes(hot.facet_names)
        plans: dict[FacetKind, NamePlan] = {}
        diffs: dict[FacetKind, RuleDiff] = {}
        existing_of: dict[FacetKind, dict[str, tuple[str | None, dict[str, object] | None]]] = {}
        desired: dict[FacetKind, dict[str, tuple[str, dict[str, object]]]] = {}
        entities0: dict[FacetKind, dict[str, tuple[int, int]]] = {}
        for index, kind in enumerate(NAME_KINDS):
            await self.report_progress(index, 4, f"{kind}: 计算规则")
            plan = await _plan_kind(self._repo, self._r18_db, kind, order_of[kind], exclude_of[kind])
            plans[kind] = plan
            existing = await self._repo.list_auto_rules(kind)
            existing_of[kind] = existing
            wanted = _desired(plan, stamp=stamp, version=version)
            # 显示名来自手动规则却属于别的牌子的牌子: 不新写规则, 已有的自动规则行原样保留.
            for name in plan.preserve:
                kept = existing.get(name)
                if kept is not None and kept[0] is not None and name not in wanted:
                    wanted[name] = (kept[0], dict(kept[1] or {}))
            desired[kind] = wanted
            diffs[kind] = diff_rules(existing, wanted)
            entities0[kind] = await self._repo.scalar_entity_counts(kind)

        result.refused = [
            reason
            for kind in NAME_KINDS
            if (reason := refusal(kind, plans[kind].rows_read, len(existing_of[kind]), len(diffs[kind].removed)))
        ]
        ops: dict[FacetKind, list[_Op]] = {k: _entity_ops(plans[k], entities0[k]) for k in NAME_KINDS}
        done: dict[FacetKind, list[FacetNamesChange]] = {}
        rejected: dict[FacetKind, list[FacetNamesRejected]] = {k: [] for k in NAME_KINDS}
        still: dict[FacetKind, list[FacetNamesMultiple]] = {k: [] for k in NAME_KINDS}

        if result.refused and not payload.dry_run:
            logger.warning("facet names sync refused", reasons=result.refused)
            await self._fill(result, plans, diffs, desired, existing_of, entities0, {}, rejected, still, applied=False)
            return TaskResult(success=False, result=result, error="; ".join(result.refused))

        if not payload.dry_run:
            # 备份先于任何写入: 备份不成功规则表与库都不动.
            if any(ops.values()) and await self._backup() is False:
                reason = "数据库备份失败, 规则与库里的名字都没有改动"
                result.refused = [reason]
                await self._fill(
                    result, plans, diffs, desired, existing_of, entities0, {}, rejected, still, applied=False
                )
                return TaskResult(success=False, result=result, error=reason)
            await self.report_progress(2, 4, "写规则")
            for kind in NAME_KINDS:
                await self._repo.replace_auto_rules(kind, desired[kind])
            await self.report_progress(3, 4, "改库里的名字")
            for kind in NAME_KINDS:
                # 备份与写规则期间刮削可能新建了显示名的实体, 按现在的实体表重算再改.
                fresh = _entity_ops(plans[kind], await self._repo.scalar_entity_counts(kind))
                done[kind], rejected[kind] = await self._apply_ops(kind, fresh)
                still[kind] = await self._still_multiple(kind, plans[kind])
        else:
            for kind in NAME_KINDS:
                done[kind] = _changes(ops[kind])
                for change in done[kind]:
                    logger.info(
                        "facet names sync: planned change (dry run)",
                        kind=str(kind),
                        old=change.old,
                        new=change.new,
                        films=change.films,
                        action=change.action,
                    )

        await self._fill(result, plans, diffs, desired, existing_of, entities0, done, rejected, still)
        logger.info(
            "facet names sync done",
            dry_run=payload.dry_run,
            studio=result.studio.model_dump(exclude={"changes"}),
            publisher=result.publisher.model_dump(exclude={"changes"}),
        )
        refused_total = sum(len(v) for v in rejected.values())
        if refused_total:
            for kind in NAME_KINDS:
                for item in rejected[kind]:
                    logger.warning("facet names sync rejected", kind=str(kind), old=item.old, new=item.new)
            return TaskResult(
                success=False,
                result=result,
                error=f"{refused_total} 个名字没能改名或并入 (已保持原名, 重跑会再试), 详见结果",
            )
        return TaskResult(success=True, result=result)

    async def _fill(
        self,
        result: FacetNamesSyncResult,
        plans: Mapping[FacetKind, NamePlan],
        diffs: Mapping[FacetKind, RuleDiff],
        desired: Mapping[FacetKind, Mapping[str, object]],
        existing: Mapping[FacetKind, Mapping[str, tuple[str | None, dict[str, object] | None]]],
        entities: Mapping[FacetKind, Mapping[str, tuple[int, int]]],
        done: Mapping[FacetKind, list[FacetNamesChange]],
        rejected: Mapping[FacetKind, list[FacetNamesRejected]],
        still: Mapping[FacetKind, list[FacetNamesMultiple]],
        *,
        applied: bool = True,
    ) -> None:
        """``applied`` 为假 (拒绝执行或备份失败) 时规则一条也没写, 规则的增改删数置 0 (计划数只在预演里给)."""
        for kind in NAME_KINDS:
            outcome = await self._summarize(
                kind, plans[kind], diffs[kind], desired[kind], done.get(kind, []), rejected[kind], still[kind]
            )
            if not applied:
                outcome.rules_added = outcome.rules_changed = outcome.rules_removed = 0
            outcome.removed_targets_in_use = _removed_targets(diffs[kind], existing[kind], entities[kind])[
                :FACET_NAMES_SAMPLE_LIMIT
            ]
            setattr(result, str(kind), outcome)

    async def _summarize(
        self,
        kind: FacetKind,
        plan: NamePlan,
        diff: RuleDiff,
        desired: Mapping[str, object],
        changes: list[FacetNamesChange],
        rejected: list[FacetNamesRejected],
        still: list[FacetNamesMultiple],
    ) -> FacetNamesKindOutcome:
        manual = await self._repo.list_manual_rules(kind)
        reasons = classify_library_names(plan, await self._repo.in_use_scalar_names(kind), manual)
        manual_brands = [
            FacetNamesManualBrand(names=list(b.names), display=b.display, conflict=b.conflict)
            for b in plan.manual_brands
        ]
        return FacetNamesKindOutcome(
            brands=plan.brands,
            skipped_brands=plan.skipped_brands,
            rules_wanted=len(desired),
            rules_added=len(diff.added),
            rules_changed=len(diff.changed),
            rules_removed=len(diff.removed),
            entities_renamed=sum(1 for c in changes if c.action == "rename"),
            entities_merged=sum(1 for c in changes if c.action == "merge"),
            films_changed=sum(c.films for c in changes),
            unmapped=len(reasons),
            unmapped_multiple=sum(1 for r in reasons.values() if r is UnmappedReason.MULTIPLE),
            unmapped_manual_conflict=sum(1 for r in reasons.values() if r is UnmappedReason.MANUAL_CONFLICT),
            changes=changes[:FACET_NAMES_SAMPLE_LIMIT],
            truncated=len(changes) > FACET_NAMES_SAMPLE_LIMIT,
            rejected=len(rejected),
            rejected_items=rejected[:FACET_NAMES_SAMPLE_LIMIT],
            still_multiple=still[:FACET_NAMES_SAMPLE_LIMIT],
            still_multiple_total=len(still),
            manual_display=manual_brands[:FACET_NAMES_SAMPLE_LIMIT],
            manual_display_total=len(manual_brands),
        )

    async def _backup(self) -> Path | bool | None:
        """做数据库在线备份. 没有数据目录 (精简构造) 时跳过返回 ``None``; 做了返回路径; 失败返回 ``False``."""
        if self._state_dir is None:
            return None
        try:
            path = await asyncio.to_thread(
                backup_sqlite_database,
                self._state_dir / DB_FILENAME,
                dest_dir=self._state_dir / BACKUP_DIRNAME / _BACKUP_SUBDIR,
                keep=_BACKUP_KEEP,
                label="facet-names",
            )
        except Exception:
            logger.error("facet names sync backup failed", exc_info=True)
            return False
        return path if path is not None else False

    async def _apply_ops(
        self, kind: FacetKind, ops: list[_Op]
    ) -> tuple[list[FacetNamesChange], list[FacetNamesRejected]]:
        """逐个改名 / 并入, 每次一个 lineage 范围 (已提交的都有第二层记录). 被拒绝的记下原因, 不影响后面的."""
        done: list[FacetNamesChange] = []
        rejected: list[FacetNamesRejected] = []
        for op in ops:
            target_id = op.target_entity
            for name, entity_id, films in op.sources:
                action: Literal["rename", "merge"]
                try:
                    if target_id is None:
                        try:
                            await self._rename(kind, entity_id, op.target)
                            target_id = entity_id
                            action = "rename"
                        except ValueError:
                            # 显示名刚被并发创建了实体 (名称已存在): 按显示名重新取实体, 改成并入.
                            found = (await self._repo.scalar_entity_counts(kind)).get(op.target)
                            if found is None or found[0] == entity_id:
                                raise
                            target_id = found[0]
                            await self._merge(kind, target_id, entity_id, op.target)
                            action = "merge"
                    else:
                        await self._merge(kind, target_id, entity_id, op.target)
                        action = "merge"
                except ValueError as exc:
                    logger.warning(
                        "facet names sync: entity change refused",
                        kind=str(kind),
                        old=name,
                        new=op.target,
                        exc_info=True,
                    )
                    rejected.append(FacetNamesRejected(old=name, new=op.target, reason=str(exc)))
                    continue
                logger.info(
                    "facet names sync: entity changed",
                    kind=str(kind),
                    old=name,
                    new=op.target,
                    films=films,
                    action=action,
                )
                done.append(FacetNamesChange(old=name, new=op.target, films=films, action=action))
        return done, rejected

    async def _rename(self, kind: FacetKind, entity_id: int, target: str) -> None:
        async with lineage_write("facet_names", decided_by="system", note=f"{kind} → {target}"):
            change = await self._repo.rename_facet_change(kind, entity_id, target)
        if change.item is None:
            raise ValueError("实体已不存在")

    async def _merge(self, kind: FacetKind, target_id: int, entity_id: int, target: str) -> None:
        async with lineage_write("facet_names", decided_by="system", note=f"{kind} → {target}"):
            change = await self._repo.merge_facets_change(kind, target_id, [entity_id])
        if change.item is None:
            raise ValueError("合并目标已不存在")

    async def _still_multiple(self, kind: FacetKind, plan: NamePlan) -> list[FacetNamesMultiple]:
        """自检: 同一个显示名 (连同它的自动规则来源名) 在库里是否仍有多个实体."""
        entities = await self._repo.scalar_entity_counts(kind)
        sources: dict[str, list[str]] = defaultdict(list)
        for name, rule in plan.rules.items():
            sources[rule.target].append(name)
        out: list[FacetNamesMultiple] = []
        for target, names in sorted(sources.items()):
            present = [n for n in (target, *sorted(names)) if n in entities]
            if len(present) > 1:
                out.append(FacetNamesMultiple(display=target, names=present))
        return out


def _removed_targets(
    diff: RuleDiff,
    existing: Mapping[str, tuple[str | None, dict[str, object] | None]],
    entities: Mapping[str, tuple[int, int]],
) -> list[FacetNamesRemovedTarget]:
    """要删的自动规则里目标在库里仍有实体的: 删规则不会把已改的名字改回去."""
    out: list[FacetNamesRemovedTarget] = []
    for name in diff.removed:
        target = existing[name][0]
        if target is not None and target in entities:
            out.append(FacetNamesRemovedTarget(source=name, target=target, films=entities[target][1]))
    return out
