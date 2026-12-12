"""FACET_NAMES_SYNC: 片商 / 厂牌显示名映射. 同一个牌子 (r18dev 的 maker_id / label_id) 在库里只留一个名字.

算法与口径见 ``db/facet_names.py``: 一个牌子的名字集合是 {name_ja, name_en}, 显示名按设置里的顺序取
(手动加的名字 > 英文 > 日文 / 厂牌只有手动 > 日文), 其余名字各写一条单跳 alias (``origin=r18dev``, 依据记 r18dev 的表与 id、
数据包导入时间、代码版本); 认不出来或对应不唯一的保持原名, 在「未映射」清单里列出.

只改数据库: 规则整批重算 (只动 ``origin=r18dev`` 的行, 手动行一律不动, 重跑结果不变), 库里已有的影片与实体用现有的
``rename_facet_change`` / ``merge_facets_change`` 改名或合并. **不提交 NFO 同步任务、不触发整理** (未整理片在存储上的旧 NFO
不许改写, 新 NFO 由整理按库内数据写出); 路由里的 ``submit_change_sync`` 不在这里调.

测试模式: 测试模式账本只记媒体库文件系统条目与 ``MediaFile.path``, 数据库里的改名与合并从来不进账本 (用户定: 还原不退回数据库),
本任务只改数据库, 照旧不记; 每部影片的改动由第二层记录 (``lineage_write("facet_names")``) 留前后值.
真跑前先做数据库在线备份 (有改名 / 合并时); 备份不成功就什么也不改.
"""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import structlog

from ..build_info import code_version
from ..config import FacetNamesConfig, HotSettings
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
    FacetNamesSyncPayload,
    FacetNamesSyncResult,
)
from .protocol import FollowupTask, TaskHandler, TaskResult

logger = structlog.get_logger()

__all__ = ["FacetNamesSyncHandler", "facet_names_followup", "unmapped_names"]

NAME_KINDS = (FacetKind.STUDIO, FacetKind.PUBLISHER)
_DB_FILENAME = "amane.db"
_BACKUP_KEEP = 5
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


async def _plan_kind(repo: Repository, db: R18Database, kind: FacetKind, order: list[NameSource]) -> NamePlan:
    rows = await load_brand_rows(db, kind)
    return plan_names(kind, rows, order, await repo.list_manual_rules(kind))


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
    repo: Repository, db: R18Database, kind: FacetKind, order: list[NameSource]
) -> list[tuple[str, int, UnmappedReason]]:
    """库里在用的名字里 r18dev 没有对应或对应不唯一的: (名字, 影片数, 原因), 影片多的在前."""
    plan = await _plan_kind(repo, db, kind, order)
    in_use = await repo.in_use_scalar_names(kind)
    reasons = classify_library_names(plan, in_use, await repo.list_manual_rules(kind))
    return sorted(((n, in_use[n], r) for n, r in reasons.items()), key=lambda x: (-x[1], x[0]))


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
        plans: dict[FacetKind, NamePlan] = {}
        diffs: dict[FacetKind, RuleDiff] = {}
        desired: dict[FacetKind, dict[str, tuple[str, dict[str, object]]]] = {}
        for index, kind in enumerate(NAME_KINDS):
            await self.report_progress(index, 4, f"{kind}: 计算规则")
            plan = await _plan_kind(self._repo, self._r18_db, kind, order_of[kind])
            plans[kind] = plan
            desired[kind] = _desired(plan, stamp=stamp, version=version)
            existing = await self._repo.list_auto_rules(kind)
            diffs[kind] = diff_rules(existing, desired[kind])

        ops: dict[FacetKind, list[_Op]] = {}
        done: dict[FacetKind, list[FacetNamesChange]] = {}
        if not payload.dry_run:
            await self.report_progress(2, 4, "写规则")
            for kind in NAME_KINDS:
                await self._repo.replace_auto_rules(kind, desired[kind])
        for kind in NAME_KINDS:
            ops[kind] = _entity_ops(plans[kind], await self._repo.scalar_entity_counts(kind))
        if not payload.dry_run:
            if any(ops.values()) and await self._backup() is False:
                return TaskResult(success=False, error="数据库备份失败, 规则已写入, 库里的名字未改动")
            await self.report_progress(3, 4, "改库里的名字")
            for kind in NAME_KINDS:
                done[kind] = await self._apply_ops(kind, ops[kind])

        for kind in NAME_KINDS:
            # 预演列计划; 真跑列实际做成的 (被拒绝的不算).
            changes = _changes(ops[kind]) if payload.dry_run else done[kind]
            setattr(result, str(kind), await self._summarize(kind, plans[kind], diffs[kind], desired[kind], changes))
        logger.info(
            "facet names sync done",
            dry_run=payload.dry_run,
            studio=result.studio.model_dump(exclude={"changes"}),
            publisher=result.publisher.model_dump(exclude={"changes"}),
        )
        return TaskResult(success=True, result=result)

    async def _summarize(
        self,
        kind: FacetKind,
        plan: NamePlan,
        diff: RuleDiff,
        desired: Mapping[str, object],
        changes: list[FacetNamesChange],
    ) -> FacetNamesKindOutcome:
        manual = await self._repo.list_manual_rules(kind)
        reasons = classify_library_names(plan, await self._repo.in_use_scalar_names(kind), manual)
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
            changes=changes[:FACET_NAMES_SAMPLE_LIMIT],
            truncated=len(changes) > FACET_NAMES_SAMPLE_LIMIT,
        )

    async def _backup(self) -> Path | bool | None:
        """做数据库在线备份. 没有数据目录 (精简构造) 时跳过返回 ``None``; 做了返回路径; 失败返回 ``False``."""
        if self._state_dir is None:
            return None
        try:
            path = await asyncio.to_thread(
                backup_sqlite_database,
                self._state_dir / _DB_FILENAME,
                dest_dir=self._state_dir / BACKUP_DIRNAME,
                keep=_BACKUP_KEEP,
                label="facet-names",
            )
        except Exception:
            logger.error("facet names sync backup failed", exc_info=True)
            return False
        return path if path is not None else False

    async def _apply_ops(self, kind: FacetKind, ops: list[_Op]) -> list[FacetNamesChange]:
        done: list[FacetNamesChange] = []
        for op in ops:
            target_id = op.target_entity
            try:
                # 一组 (一个显示名) 一个第二层记录范围; 改动不进 NFO 同步.
                async with lineage_write("facet_names", decided_by="system", note=f"{kind} → {op.target}"):
                    for index, (name, entity_id, films) in enumerate(op.sources):
                        if target_id is None and index == 0:
                            await self._repo.rename_facet_change(kind, entity_id, op.target)
                            target_id = entity_id
                            done.append(FacetNamesChange(old=name, new=op.target, films=films, action="rename"))
                        else:
                            assert target_id is not None
                            await self._repo.merge_facets_change(kind, target_id, [entity_id])
                            done.append(FacetNamesChange(old=name, new=op.target, films=films, action="merge"))
            except ValueError:
                logger.warning(
                    "facet names sync: entity change refused", kind=str(kind), target=op.target, exc_info=True
                )
        return done
