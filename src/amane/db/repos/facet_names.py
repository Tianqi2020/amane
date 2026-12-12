"""片商 / 厂牌显示名同步用的读写: 自动规则 (origin=r18dev) 的整批重算与库内名字的读取. 只改数据库."""

from collections.abc import Mapping
from typing import Any

from sqlalchemy import func
from sqlmodel import col, select

from ...utils.name_key import match_key
from ..facet_names import RuleDiff, diff_rules
from ..facet_rules import RuleEntry
from ..models import FacetKind, FacetRule, FacetRuleAction, FacetRuleOrigin
from ..repo_types import _utcnow
from .base import RepositoryMixinBase, acquire_write_lock
from .facet_helpers import SCALAR_FACETS

NAME_KINDS = (FacetKind.STUDIO, FacetKind.PUBLISHER)


def _check_kind(kind: FacetKind) -> None:
    if kind not in NAME_KINDS:
        raise ValueError(f"facet kind {kind} 没有显示名映射")


class FacetNamesRepoMixin(RepositoryMixinBase):
    async def list_manual_rules(self, kind: FacetKind) -> dict[str, RuleEntry]:
        """这一类里人手建的规则 (任何 action), 按来源名."""
        _check_kind(kind)
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(FacetRule).where(
                        col(FacetRule.kind) == kind, col(FacetRule.origin) == FacetRuleOrigin.MANUAL
                    )
                )
            ).all()
        return {r.source_name: RuleEntry(action=FacetRuleAction(r.action), target_name=r.target_name) for r in rows}

    async def list_auto_rules(self, kind: FacetKind) -> dict[str, tuple[str | None, dict[str, Any] | None]]:
        """这一类里自动算出的规则: 来源名 → (目标, 依据)."""
        _check_kind(kind)
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(FacetRule).where(
                        col(FacetRule.kind) == kind, col(FacetRule.origin) == FacetRuleOrigin.R18DEV
                    )
                )
            ).all()
        return {r.source_name: (r.target_name, r.evidence) for r in rows}

    async def scalar_entity_counts(self, kind: FacetKind) -> dict[str, tuple[int, int]]:
        """片商 / 发行商实体: 名字 → (实体 id, 用这个名字的影片数). 影片数按影片上的真值列数, 没有影片的实体是 0."""
        _check_kind(kind)
        spec = SCALAR_FACETS[kind]
        async with self._session() as session:
            counts = {
                str(name): int(n)
                for name, n in (await session.exec(select(spec.meta_col, func.count()).group_by(spec.meta_col))).all()
                if name
            }
            rows = (await session.exec(select(col(spec.entity.id), col(spec.entity.name)))).all()
        return {str(name): (int(i), counts.get(str(name), 0)) for i, name in rows if i is not None}

    async def in_use_scalar_names(self, kind: FacetKind) -> dict[str, int]:
        """影片上在用的片商 / 发行商名字 → 影片数."""
        _check_kind(kind)
        spec = SCALAR_FACETS[kind]
        async with self._session() as session:
            rows = (await session.exec(select(spec.meta_col, func.count()).group_by(spec.meta_col))).all()
        return {str(name): int(n) for name, n in rows if name}

    async def replace_auto_rules(self, kind: FacetKind, desired: Mapping[str, tuple[str, dict[str, Any]]]) -> RuleDiff:
        """把这一类的自动规则整批换成 ``desired`` (来源名 → (目标 alias, 依据)); 只动 origin=r18dev 的行.

        来源名已有手动规则的不写 (手动行一律不动). 目标与依据里的表 / id 都没变的行原样保留 (依据里的导入时间不刷新),
        所以同样的输入再跑一次没有任何改动.
        """
        _check_kind(kind)
        async with self._write_session() as session:
            await acquire_write_lock(session)
            rows = list((await session.exec(select(FacetRule).where(col(FacetRule.kind) == kind))).all())
            by_name = {r.source_name: r for r in rows}
            manual = {n for n, r in by_name.items() if r.origin == FacetRuleOrigin.MANUAL}
            usable = {n: v for n, v in desired.items() if n not in manual}
            existing = {
                n: (r.target_name, r.evidence) for n, r in by_name.items() if r.origin == FacetRuleOrigin.R18DEV
            }
            diff = diff_rules(existing, usable)
            now = _utcnow()
            # 没变的行也要把比对键补齐 / 刷新 (比对键的算法改过, 旧行的键对不上就找不到).
            for name, row in by_name.items():
                if (
                    name in usable
                    and name not in diff.changed
                    and row.origin == FacetRuleOrigin.R18DEV
                    and row.source_key != match_key(name)
                ):
                    row.source_key = match_key(name)
                    session.add(row)
            for name in diff.removed:
                await session.delete(by_name[name])
            for name in diff.changed:
                row = by_name[name]
                row.action = FacetRuleAction.ALIAS
                row.target_name, row.evidence = usable[name]
                row.source_key = match_key(name)
                row.updated_at = now
                session.add(row)
            for name in diff.added:
                target, evidence = usable[name]
                session.add(
                    FacetRule(
                        kind=kind,
                        source_name=name,
                        action=FacetRuleAction.ALIAS,
                        target_name=target,
                        origin=FacetRuleOrigin.R18DEV,
                        evidence=evidence,
                        source_key=match_key(name),
                        created_at=now,
                        updated_at=now,
                    )
                )
            await session.commit()
            return diff
