"""片商 / 厂牌显示名同步用的读写: 自动规则 (origin=r18dev) 的整批重算与库内名字的读取. 只改数据库."""

from collections.abc import Collection, Mapping
from typing import Any

from sqlalchemy import bindparam, func, text
from sqlalchemy import delete as sqla_delete
from sqlalchemy import select as sa_select
from sqlmodel import col, select

from ...utils.name_key import match_key
from ..facet_names import FilmRef, RuleDiff, diff_rules
from ..facet_rules import RuleEntry
from ..models import FacetKind, FacetRule, FacetRuleAction, FacetRuleOrigin, Metadata
from ..repo_types import _utcnow
from ..siblings import year_of
from .base import RepositoryMixinBase, acquire_write_lock, chunks
from .facet_dedup_reviews import SNAPSHOT_LIVE_SQL, _snapshot_match_sql
from .facet_helpers import SCALAR_FACETS, _get_or_create_named
from .orphans import scan_orphans

NAME_KINDS = (FacetKind.STUDIO, FacetKind.PUBLISHER)


def _film_ref(metadata_id: object, number: object, release: object, variant: object) -> FilmRef:
    """影片引用; 年份与刮削取法一致 (variant 是四位年份时取它, 否则取发行日里的年份)."""
    text_variant = str(variant or "")
    year = int(text_variant) if text_variant.isdigit() and len(text_variant) == 4 else year_of(str(release or ""))
    if not isinstance(metadata_id, int):
        raise TypeError(f"metadata_id 应为整数: {metadata_id!r}")
    return FilmRef(metadata_id=metadata_id, number=str(number), year=year)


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

    async def films_by_scalar_names(self, kind: FacetKind, names: Collection[str]) -> dict[str, list[FilmRef]]:
        """带这些片商 / 发行商名字的影片: 名字 → 影片 (id、番号、发行年份), 按影片 id 排. 年份与刮削取法一致: variant 是四位年份时取它, 否则取 ``release`` 里的年份, 取不到为 ``None``."""
        _check_kind(kind)
        spec = SCALAR_FACETS[kind]
        out: dict[str, list[FilmRef]] = {}
        async with self._session() as session:
            conn = await session.connection()
            for chunk in chunks(sorted(set(names))):
                rows = (
                    await conn.execute(
                        sa_select(
                            col(Metadata.id),
                            col(Metadata.number),
                            col(Metadata.release),
                            col(Metadata.variant),
                            spec.meta_col,
                        )
                        .where(spec.meta_col.in_(chunk))
                        .order_by(col(Metadata.id))
                    )
                ).all()
                for metadata_id, number, release, variant, name in rows:
                    if metadata_id is None:
                        continue
                    out.setdefault(str(name), []).append(_film_ref(metadata_id, number, release, variant))
        return out

    async def raw_name_spellings(self, kind: FacetKind, keys: Collection[str]) -> dict[str, set[str]]:
        """原始快照 (``Metadata.raw`` 各站点, 含旧 NFO) 里这一字段出现过的写法里, 比对键落在 ``keys`` 里的: 比对键 → 写法.

        一次 ``SELECT DISTINCT`` 取回这一字段的全部写法, 比对键在 Python 里算 (与刮削对齐实体用的是同一个 ``match_key``), 所以只差大小写 / 全半角 / 标点的写法也找得到.
        """
        _check_kind(kind)
        wanted = set(keys)
        field = str(kind)
        out: dict[str, set[str]] = {}
        if not wanted:
            return out
        async with self._session() as session:
            connection = await session.connection()
            rows = (
                await connection.execute(
                    text(
                        f"SELECT DISTINCT json_extract(je.value, '$.{field}') FROM metadata m, json_each(m.raw) je "
                        f"WHERE je.type = 'object' AND {SNAPSHOT_LIVE_SQL} AND json_extract(je.value, '$.{field}') IS NOT NULL"
                    )
                )
            ).all()
        for (value,) in rows:
            if isinstance(value, str) and (key := match_key(value)) in wanted:
                out.setdefault(key, set()).add(value)
        return out

    async def films_with_raw_names(
        self, kind: FacetKind, names: Collection[str]
    ) -> dict[str, list[tuple[FilmRef, str]]]:
        """原始快照 (``Metadata.raw`` 各站点, 含旧 NFO) 里这一字段出现过这些名字的影片: 名字 → [(影片, 它现在的值)], 按影片 id 排.

        规则会把新写入的值直接改成目标, 库里的列已看不出原来的写法, 只有 raw 里还留着; 过期 / 身份没放行的快照不算 (与查重取来源同一套判定).
        """
        _check_kind(kind)
        field = str(kind)
        out: dict[str, list[tuple[FilmRef, str]]] = {}
        seen: set[tuple[str, int]] = set()
        async with self._session() as session:
            connection = await session.connection()
            for chunk in chunks(sorted(set(names))):
                query = text(
                    f"SELECT DISTINCT m.id, m.number, m.release, m.variant, m.{field}, "
                    f"json_extract(je.value, '$.{field}') FROM metadata m, json_each(m.raw) je "
                    f"WHERE je.type = 'object' AND {_snapshot_match_sql(field)} ORDER BY m.id"
                ).bindparams(bindparam("names", expanding=True))
                for metadata_id, number, release, variant, current, matched in (
                    await connection.execute(query, {"names": chunk})
                ).all():
                    if metadata_id is None or not current or (str(matched), int(metadata_id)) in seen:
                        continue
                    seen.add((str(matched), int(metadata_id)))
                    out.setdefault(str(matched), []).append(
                        (_film_ref(metadata_id, number, release, variant), str(current))
                    )
        return out

    async def set_film_scalar_name(self, kind: FacetKind, metadata_id: int, old: str, new: str) -> bool:
        """把一部片的片商 / 发行商从 ``old`` 改成 ``new`` (显示名的实体没有就建); 片的值已不是 ``old`` (被别处改了) 时什么也不做返回 ``False``.

        只改这一部片的真值列; 要在 ``lineage_write`` 范围里调用 (守卫据此留前后值). 旧名字的实体不动, 由调用方决定要不要清理.
        """
        _check_kind(kind)
        spec = SCALAR_FACETS[kind]
        async with self._write_session() as session:
            await acquire_write_lock(session)
            meta = await session.get(Metadata, metadata_id)
            if meta is None:
                return False
            if getattr(meta, str(kind)) == new:
                return True  # 已经是新名 (备份期间被别处改成了一样的): 算完成, 不再写
            if getattr(meta, str(kind)) != old:
                return False
            setattr(meta, str(kind), new)
            meta.updated_at = _utcnow()
            session.add(meta)
            await _get_or_create_named(session, spec.entity, new)
            await session.commit()
        return True

    async def delete_unused_scalar_entities(self, kind: FacetKind, names: Collection[str]) -> list[str]:
        """这些名字的实体里没有影片在用、用户也没动过 (没收藏、不在分类规则与查重记录里: 与孤儿清理同一套判定) 的删掉, 返回删掉的名字."""
        _check_kind(kind)
        wanted = set(names)
        if not wanted:
            return []
        spec = SCALAR_FACETS[kind]
        async with self._write_session() as session:
            await acquire_write_lock(session)
            [scan] = await scan_orphans(session, [kind])
            hits = [item for item in scan.items if item.name in wanted]
            for chunk in chunks([item.id for item in hits]):
                await session.exec(sqla_delete(spec.entity).where(col(spec.entity.id).in_(chunk)))
            await session.commit()
        return [item.name for item in hits]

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
