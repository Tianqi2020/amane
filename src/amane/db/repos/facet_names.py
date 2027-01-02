"""片商 / 厂牌显示名同步用的读写: 自动规则 (origin=r18dev) 的整批重算与库内名字的读取. 只改数据库."""

from collections.abc import Collection, Mapping
from typing import Any

from sqlalchemy import bindparam, func, text
from sqlalchemy import select as sa_select
from sqlmodel import col, select

from ...undo import recording, staged  # (fork)
from ...utils.name_key import match_key
from ..facet_names import FilmRef, RuleDiff, SitedName, SnapshotBrandId, diff_rules, evidence_identity
from ..facet_rules import BRAND_ID_KEYS, PRIMARY_NAME_SITES, RuleEntry
from ..models import (
    FacetFilmRule,
    FacetFilmRuleRemoval,
    FacetKind,
    FacetNameRevert,
    FacetRule,
    FacetRuleAction,
    FacetRuleChange,
    FacetRuleOrigin,
    Metadata,
    SortOrder,
)
from ..repo_types import _utcnow
from ..review_sort import FilmRuleSortField, order_clauses
from ..siblings import year_of
from ..task_ids import since_task
from .base import RepositoryMixinBase, acquire_write_lock, chunks
from .facet_dedup_reviews import SNAPSHOT_LIVE_SQL, _snapshot_match_sql
from .facet_helpers import SCALAR_FACETS, _get_or_create_named
from .facet_locks import FACET_LOCK_COLUMN, user_locked_facets  # (fork)
from .manual_rules import redirect_through_manual  # (fork)
from .orphans import OrphanKindScan, prune_recorded, scan_orphans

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

    async def films_with_sited_raw_names(self, kind: FacetKind, names: Collection[str]) -> dict[str, list[SitedName]]:
        """``films_with_raw_names`` 的分站版: 名字 → 每部片每个站快照里的写法, 带「这个站是不是这部片这个字段实际取值的站」.

        ``Metadata.field_sources`` 里这个字段指向的站才是这部片的值的来源; 别的站写的 (旧 NFO、母公司、发行方) 只是旁证.
        """
        _check_kind(kind)
        field = str(kind)
        out: dict[str, list[SitedName]] = {}
        seen: set[tuple[str, int, str]] = set()
        async with self._session() as session:
            connection = await session.connection()
            for chunk in chunks(sorted(set(names))):
                query = text(
                    f"SELECT DISTINCT m.id, m.number, m.release, m.variant, m.{field}, "
                    f"json_extract(je.value, '$.{field}'), je.key, json_extract(m.field_sources, '$.{field}') "
                    f"FROM metadata m, json_each(m.raw) je "
                    f"WHERE je.type = 'object' AND {_snapshot_match_sql(field)} ORDER BY m.id, je.key"
                ).bindparams(bindparam("names", expanding=True))
                for metadata_id, number, release, variant, current, matched, site, source in (
                    await connection.execute(query, {"names": chunk})
                ).all():
                    if metadata_id is None or not current or (str(matched), int(metadata_id), str(site)) in seen:
                        continue
                    seen.add((str(matched), int(metadata_id), str(site)))
                    out.setdefault(str(matched), []).append(
                        SitedName(
                            _film_ref(metadata_id, number, release, variant),
                            str(current),
                            str(matched),
                            str(site),
                            str(source) if source else None,
                        )
                    )
        return out

    # --- 逐片结论 (facet_film_rules) ---

    async def film_raw_spellings(
        self, kind: FacetKind, metadata_ids: Collection[int], *, site: str | None = None
    ) -> dict[int, set[str]]:
        """这些片各站原始快照 (``Metadata.raw``) 里这个字段写过的名字 (不含空值与带下划线的内部键); ``site`` 给出时只看这个站的."""
        _check_kind(kind)
        out: dict[int, set[str]] = {}
        ids = sorted(set(metadata_ids))
        async with self._session() as session:
            for start in range(0, len(ids), 500):
                rows = await session.exec(
                    select(Metadata.id, Metadata.raw).where(col(Metadata.id).in_(ids[start : start + 500]))
                )
                for metadata_id, raw in rows.all():
                    if metadata_id is None:
                        continue
                    for key, snap in (raw or {}).items():
                        if site is not None and key.split(":", 1)[0] != site:
                            continue
                        if not isinstance(snap, dict) or snap.get("_stale") is not None:
                            continue  # 过期的快照可能是别的片的
                        identity = snap.get("_identity")
                        if identity is not None and not (
                            isinstance(identity, dict) and identity.get("state") == "released"
                        ):
                            continue  # 身份没放行 (与 SNAPSHOT_LIVE_SQL 同一口径: 有 _identity 且状态不是 released 的都不要)
                        value = snap.get(str(kind))
                        if isinstance(value, str) and value.strip():
                            out.setdefault(metadata_id, set()).add(value.strip())
        return out

    async def r18_snapshot_brand_ids(self, kind: FacetKind) -> list[SnapshotBrandId]:
        """快照里记着 r18dev 牌子编号的片 (一次读出, 同步按需拿它和现查的比): 影片、快照里的编号、快照记的 r18dev 行 (``external_id``)、
        这个字段是不是取自 r18dev. 只取有效快照 (不过期、身份放行), 取第一个带编号的 r18dev 快照 (与刮削核对同一口径, ``r18_ids_from_snapshots``);
        这个字段实际取值的站是 dmm 的片不算 (刮削照常套规则、不按编号核对)."""
        _check_kind(kind)
        field, id_key = str(kind), BRAND_ID_KEYS[kind]
        out: list[SnapshotBrandId] = []
        seen: set[int] = set()
        async with self._session() as session:
            connection = await session.connection()
            query = text(
                "SELECT m.id, m.number, m.release, m.variant, json_extract(m.field_sources, :source_path), "
                f"json_extract(je.value, '$.{id_key}'), json_extract(je.value, '$.external_id') "
                "FROM metadata m, json_each(m.raw) je "
                f"WHERE je.type = 'object' AND (je.key = 'r18dev' OR je.key LIKE 'r18dev:%') AND {SNAPSHOT_LIVE_SQL} "
                f"AND json_type(je.value, '$.{id_key}') = 'integer' ORDER BY m.id, je.id"
            )
            for metadata_id, number, release, variant, source, brand_id, content_id in (
                await connection.execute(query, {"source_path": f"$.{field}"})
            ).all():
                if metadata_id is None or int(metadata_id) in seen:
                    continue
                seen.add(int(metadata_id))
                site = str(source or "").split(":", 1)[0]
                if site in PRIMARY_NAME_SITES - {"r18dev"}:  # 取值站是 dmm 的片不查 (与刮削核对同一口径)
                    continue
                out.append(
                    SnapshotBrandId(
                        _film_ref(metadata_id, number, release, variant),
                        int(brand_id),
                        str(content_id) if content_id else None,
                        site == "r18dev",
                    )
                )
        return out

    async def film_rule_states(self, kind: FacetKind) -> list[tuple[int, str, int | None, str | None, str]]:
        """所有逐片结论涉及的片: (影片 id, 番号, 发行年份, 这个字段现在的值, 结论的目标); 同一部片只出一行."""
        _check_kind(kind)
        spec = SCALAR_FACETS[kind]
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(FacetFilmRule.metadata_id, FacetFilmRule.target_name).where(col(FacetFilmRule.kind) == kind)
                )
            ).all()
            targets = {int(m): t for m, t in rows}
            out: list[tuple[int, str, int | None, str | None, str]] = []
            ids = sorted(targets)
            for start in range(0, len(ids), 500):
                metas = await session.exec(
                    select(Metadata.id, Metadata.number, Metadata.release, spec.meta_col).where(
                        col(Metadata.id).in_(ids[start : start + 500])
                    )
                )
                for metadata_id, number, release, value in metas.all():
                    if metadata_id is None:
                        continue
                    year = int(str(release)[:4]) if release and str(release)[:4].isdigit() else None
                    out.append((metadata_id, str(number), year, value, targets[metadata_id]))
        return out

    async def upsert_film_rules(
        self, kind: FacetKind, items: Collection[tuple[int, str, str]], *, task_id: int | None
    ) -> int:
        """记下逐片结论 (影片 id, 来源名, 目标名); 同一键已有时改目标 (前一个目标记进 ``previous_target``, 撤回时改回). 返回新增或改动的条数."""
        _check_kind(kind)
        done = 0
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for metadata_id, source, target in sorted(set(items)):
                if source == target:
                    continue
                row = (
                    await session.exec(
                        select(FacetFilmRule).where(
                            col(FacetFilmRule.kind) == kind,
                            col(FacetFilmRule.metadata_id) == metadata_id,
                            col(FacetFilmRule.source_name) == source,
                        )
                    )
                ).first()
                if row is None:
                    session.add(
                        FacetFilmRule(
                            kind=kind, metadata_id=metadata_id, source_name=source, target_name=target, task_id=task_id
                        )
                    )
                    done += 1
                elif row.target_name != target:
                    row.previous_target, row.target_name = row.target_name, target
                    row.previous_task_id, row.task_id = row.task_id, task_id
                    row.created_at = _utcnow()  # (fork) 撤回只认不早于任务创建时间的记录 (``since_task``)
                    session.add(row)
                    done += 1
            # 同一部片同一个字段的结论只有一个去向: 别的来源名的结论跟着改成新目标, 来源名恰好等于新目标的 (会把新值改回去) 删掉.
            targets: dict[int, str] = {}
            for metadata_id, source, target in sorted(set(items)):
                if source != target:
                    targets.setdefault(metadata_id, target)
            siblings: dict[int, list[FacetFilmRule]] = {}
            for chunk in chunks(sorted(targets)):
                stmt = select(FacetFilmRule).where(
                    col(FacetFilmRule.kind) == kind, col(FacetFilmRule.metadata_id).in_(chunk)
                )
                for found in (await session.exec(stmt.order_by(col(FacetFilmRule.id)))).all():
                    siblings.setdefault(found.metadata_id, []).append(found)
            for metadata_id, target in sorted(targets.items()):
                for sibling in siblings.get(metadata_id, []):
                    if sibling.source_name == target:
                        if task_id is not None:  # 删之前记下, 撤回这次同步时补回
                            session.add(
                                FacetFilmRuleRemoval(
                                    kind=kind,
                                    metadata_id=metadata_id,
                                    source_name=sibling.source_name,
                                    target_name=sibling.target_name,
                                    task_id=sibling.task_id,
                                    previous_target=sibling.previous_target,
                                    previous_task_id=sibling.previous_task_id,
                                    removed_by_task_id=task_id,
                                )
                            )
                        await session.delete(sibling)
                    elif sibling.target_name != target:
                        sibling.previous_target, sibling.target_name = sibling.target_name, target
                        sibling.previous_task_id, sibling.task_id = sibling.task_id, task_id
                        sibling.created_at = _utcnow()
                        session.add(sibling)
                        done += 1
            await session.commit()
        return done

    async def list_film_rules(
        self,
        kind: FacetKind | None,
        *,
        offset: int = 0,
        limit: int = 50,
        sort: FilmRuleSortField | None = None,
        order: SortOrder | None = None,
    ) -> tuple[list[tuple[FacetFilmRule, str | None]], int]:
        """逐片结论 (只读): 默认新的在前 (按时间、编号倒序), ``sort`` 给定时按所选列 (同键仍按默认顺序), 带影片番号; 返回 (这一页, 总数). ``kind`` 为空时片商与发行商都列."""
        if kind is not None:
            _check_kind(kind)
        kinds = [kind] if kind is not None else list(NAME_KINDS)
        async with self._session() as session:
            total = (
                await session.exec(
                    select(func.count()).select_from(FacetFilmRule).where(col(FacetFilmRule.kind).in_(kinds))
                )
            ).one()
            rows = (
                await session.exec(
                    select(FacetFilmRule, Metadata.number)
                    .join(Metadata, col(Metadata.id) == col(FacetFilmRule.metadata_id), isouter=True)
                    .where(col(FacetFilmRule.kind).in_(kinds))
                    .order_by(
                        *order_clauses(
                            {
                                FilmRuleSortField.KIND: [col(FacetFilmRule.kind)],
                                FilmRuleSortField.NUMBER: [col(Metadata.number)],
                                FilmRuleSortField.SOURCE: [col(FacetFilmRule.source_name)],
                                FilmRuleSortField.TARGET: [col(FacetFilmRule.target_name)],
                                FilmRuleSortField.TASK: [col(FacetFilmRule.task_id)],
                                FilmRuleSortField.TIME: [col(FacetFilmRule.created_at)],
                            },
                            sort,
                            order,
                            [col(FacetFilmRule.created_at).desc(), col(FacetFilmRule.id).desc()],
                        )
                    )
                    .offset(offset)
                    .limit(limit)
                )
            ).all()
        return [(row, number) for row, number in rows], int(total)

    async def film_rules_of_task(self, kind: FacetKind, task_id: int) -> list[FacetFilmRule]:
        _check_kind(kind)
        async with self._session() as session:
            return list(
                (
                    await session.exec(
                        select(FacetFilmRule).where(
                            col(FacetFilmRule.kind) == kind,
                            col(FacetFilmRule.task_id) == task_id,
                            since_task(col(FacetFilmRule.created_at), task_id),
                        )
                    )
                ).all()
            )

    async def revert_film_rules(self, kind: FacetKind, task_id: int, *, apply: bool = True) -> tuple[int, int, int]:
        """撤回一次同步的逐片结论: 那次新建的删掉, 改写过的改回原目标, 那次为不把新值改回去而删掉的兄弟结论补回
        (这部片这个来源名现在已有结论的不补). 返回 (删掉的, 改回的, 补回的) 条数."""
        _check_kind(kind)
        deleted = restored = recovered = 0
        async with self._write_session() if apply else self._session() as session:
            if apply:
                await acquire_write_lock(session)
            rows = (
                await session.exec(
                    select(FacetFilmRule).where(
                        col(FacetFilmRule.kind) == kind,
                        col(FacetFilmRule.task_id) == task_id,
                        since_task(col(FacetFilmRule.created_at), task_id),
                    )
                )
            ).all()
            for row in rows:
                if row.previous_target is None:
                    deleted += 1
                    if apply:
                        await session.delete(row)
                else:
                    restored += 1
                    if apply:
                        row.target_name, row.previous_target = row.previous_target, None
                        row.task_id, row.previous_task_id = row.previous_task_id, None
                        session.add(row)
            if apply:
                await session.flush()  # 先落下面的删除, 再补回同键的结论
            removals = (
                await session.exec(
                    select(FacetFilmRuleRemoval).where(
                        col(FacetFilmRuleRemoval.kind) == kind,
                        col(FacetFilmRuleRemoval.removed_by_task_id) == task_id,
                        since_task(col(FacetFilmRuleRemoval.created_at), task_id),
                    )
                )
            ).all()
            for removal in removals:
                present = (
                    await session.exec(
                        select(FacetFilmRule).where(
                            col(FacetFilmRule.kind) == kind,
                            col(FacetFilmRule.metadata_id) == removal.metadata_id,
                            col(FacetFilmRule.source_name) == removal.source_name,
                        )
                    )
                ).first()
                if present is None:
                    recovered += 1
                    if apply:
                        session.add(
                            FacetFilmRule(
                                kind=kind,
                                metadata_id=removal.metadata_id,
                                source_name=removal.source_name,
                                target_name=removal.target_name,
                                task_id=removal.task_id,
                                previous_target=removal.previous_target,
                                previous_task_id=removal.previous_task_id,
                            )
                        )
                if apply:
                    await session.delete(removal)
            if apply:
                await session.commit()
        return deleted, restored, recovered

    async def film_scalar_values(
        self, kind: FacetKind, keys: Collection[tuple[str, str]]
    ) -> dict[tuple[str, str], tuple[int, str | None]]:
        """(番号, variant) → (影片 id, 现在的片商 / 发行商名字); 找不到的片不在结果里."""
        _check_kind(kind)
        spec = SCALAR_FACETS[kind]
        wanted = set(keys)
        asked: dict[tuple[str, str], list[tuple[str, str]]] = {}  # (fork) 番号忽略大小写: 折叠后的键 -> 传入的键
        for key in wanted:
            asked.setdefault((key[0].casefold(), key[1]), []).append(key)
        out: dict[tuple[str, str], tuple[int, str | None]] = {}
        async with self._session() as session:
            conn = await session.connection()
            for chunk in chunks(sorted({number for number, _ in wanted})):
                rows = (
                    await conn.execute(
                        sa_select(col(Metadata.id), col(Metadata.number), col(Metadata.variant), spec.meta_col).where(
                            col(Metadata.number).collate("NOCASE").in_(chunk)
                        )
                    )
                ).all()
                for metadata_id, number, variant, value in rows:
                    if metadata_id is None:
                        continue
                    for key in asked.get((str(number).casefold(), str(variant or "")), ()):
                        out[key] = (int(metadata_id), str(value) if value is not None else None)
        return out

    async def dmm_name_films(self, kind: FacetKind) -> dict[str, list[FilmRef]]:
        """库里各片在 DMM 快照 (``Metadata.raw['dmm']``, 过期 / 身份没放行的不算) 里这一字段的写法: 写法 → 影片 (id、番号、发行年份), 按影片 id 排.

        显示名取 DMM 写法时用 (r18dev 里没有 DMM 原样的厂牌名, 那边只是规整过的名字). 写法 strip 后为空的不算.
        """
        _check_kind(kind)
        field = str(kind)
        live = (
            "json_extract(m.raw, '$.dmm._stale') IS NULL AND (json_extract(m.raw, '$.dmm._identity') IS NULL "
            "OR json_extract(m.raw, '$.dmm._identity.state') = 'released')"
        )
        out: dict[str, list[FilmRef]] = {}
        async with self._session() as session:
            connection = await session.connection()
            rows = (
                await connection.execute(
                    text(
                        f"SELECT m.id, m.number, m.release, m.variant, json_extract(m.raw, '$.dmm.{field}') "
                        f"FROM metadata m WHERE json_type(m.raw, '$.dmm') = 'object' AND {live} "
                        f"AND json_type(m.raw, '$.dmm.{field}') = 'text' ORDER BY m.id"
                    )
                )
            ).all()
        for metadata_id, number, release, variant, value in rows:
            spelling = str(value).strip()
            if metadata_id is not None and spelling:
                out.setdefault(spelling, []).append(_film_ref(metadata_id, number, release, variant))
        return out

    async def set_film_scalar_name(self, kind: FacetKind, metadata_id: int, old: str, new: str) -> bool:
        """把一部片的片商 / 发行商从 ``old`` 改成 ``new`` (显示名的实体没有就建); 片的值已不是 ``old`` (被别处改了) 或字段被用户锁住时什么也不做返回 ``False``.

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
            if str(kind) in (await user_locked_facets(session, [metadata_id])).get(metadata_id, ()):  # (fork) A-18
                return False
            setattr(meta, str(kind), new)
            meta.updated_at = _utcnow()
            session.add(meta)
            await _get_or_create_named(session, spec.entity, new)
            await session.commit()
        return True

    async def user_locked_films(self, kind: FacetKind, metadata_ids: Collection[int]) -> set[int]:
        """(fork) 这些影片里, 用户锁住了这一分类字段的."""
        async with self._session() as session:
            locked = await user_locked_facets(session, metadata_ids)
        return {metadata_id for metadata_id, fields in locked.items() if FACET_LOCK_COLUMN[kind] in fields}

    async def delete_unused_scalar_entities(self, kind: FacetKind, names: Collection[str]) -> list[str]:
        """这些名字的实体里没有影片在用、用户也没动过 (没收藏、不在分类规则与查重记录里: 与孤儿清理同一套判定) 的删掉, 返回删掉的名字."""
        _check_kind(kind)
        wanted = set(names)
        if not wanted:
            return []
        async with self._write_session() as session, staged(session) as records:
            await acquire_write_lock(session)
            [scan] = await scan_orphans(session, [kind])
            hits = [item for item in scan.items if item.name in wanted]
            done = await prune_recorded(
                session,
                [OrphanKindScan(kind=kind, items=hits)],
                records,
                context="名字同步时清掉",
                withdraw_reviews=False,
            )
            await records.commit()
        return [item.name for item in hits] if done else []

    async def replace_auto_rules(
        self, kind: FacetKind, desired: Mapping[str, tuple[str, dict[str, Any]]], *, task_id: int | None = None
    ) -> RuleDiff:
        """把这一类的自动规则整批换成 ``desired`` (来源名 → (目标 alias, 依据)); 只动 origin=r18dev 的行.

        来源名已有手动规则的不写 (手动行一律不动), 目标是手动别名来源名的改指到手动别名的目标. 目标与依据里的表 / id 都没变的行原样保留 (依据里的导入时间不刷新, 只有原来是空而现在取得到时补上),
        所以同样的输入再跑一次没有任何改动. 新增 / 修改 / 删除的前后值记进 ``facet_rule_changes`` (带任务号), 撤回那次同步时按它恢复.
        """
        _check_kind(kind)
        async with self._write_session() as session:
            await acquire_write_lock(session)
            rows = list((await session.exec(select(FacetRule).where(col(FacetRule.kind) == kind))).all())
            by_name = {r.source_name: r for r in rows}
            manual_rows = {n: r for n, r in by_name.items() if r.origin == FacetRuleOrigin.MANUAL}
            manual = set(manual_rows)
            # (fork) 目标恰是手动别名来源名的改指到手动别名的目标, 规则保持一跳 (db/repos/manual_rules.py)
            usable = redirect_through_manual({n: v for n, v in desired.items() if n not in manual}, manual_rows)
            existing = {
                n: (r.target_name, r.evidence) for n, r in by_name.items() if r.origin == FacetRuleOrigin.R18DEV
            }
            diff = diff_rules(existing, usable)
            now = _utcnow()
            if task_id is not None:
                # 这次同步记过规则的前后值 (哪怕一条都没变): 撤回时靠它分辨「新版本跑的」与没有这份记录的旧任务.
                session.add(FacetRuleChange(task_id=task_id, kind=kind, source_name="", change="run", created_at=now))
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
            for name in diff.stamped:
                row = by_name[name]
                if evidence_identity(row.evidence) != evidence_identity(usable[name][1]):
                    row.evidence = usable[name][1]  # 目标没变、依据变了: 整份换成新依据 (不记改动)
                else:
                    stamp = {k: v for k, v in usable[name][1].items() if k in ("imported_at", "imported_at_basis")}
                    row.evidence = {**(row.evidence or {}), **stamp}
                session.add(row)
            for name in diff.removed:
                row = by_name[name]
                session.add(
                    FacetRuleChange(
                        task_id=task_id,
                        kind=kind,
                        source_name=name,
                        change="removed",
                        before_target=row.target_name,
                        before_evidence=row.evidence,
                        created_at=now,
                    )
                )
                await session.delete(row)
            for name in diff.changed:
                row = by_name[name]
                session.add(
                    FacetRuleChange(
                        task_id=task_id,
                        kind=kind,
                        source_name=name,
                        change="changed",
                        before_target=row.target_name,
                        before_evidence=row.evidence,
                        after_target=usable[name][0],
                        after_evidence=usable[name][1],
                        created_at=now,
                    )
                )
                row.action = FacetRuleAction.ALIAS
                row.target_name, row.evidence = usable[name]
                row.source_key = match_key(name)
                row.updated_at = now
                session.add(row)
            for name in diff.added:
                target, evidence = usable[name]
                session.add(
                    FacetRuleChange(
                        task_id=task_id,
                        kind=kind,
                        source_name=name,
                        change="added",
                        after_target=target,
                        after_evidence=evidence,
                        created_at=now,
                    )
                )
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

    # --- 撤回 ---

    async def list_rule_changes(self, kind: FacetKind, task_id: int) -> list[FacetRuleChange]:
        """某次同步写规则时记下的前后值 (按记录顺序)."""
        _check_kind(kind)
        async with self._session() as session:
            return list(
                (
                    await session.exec(
                        select(FacetRuleChange)
                        .where(
                            col(FacetRuleChange.kind) == kind,
                            col(FacetRuleChange.task_id) == task_id,
                            since_task(col(FacetRuleChange.created_at), task_id),
                        )
                        .order_by(col(FacetRuleChange.id))
                    )
                ).all()
            )

    async def revert_rules(
        self,
        kind: FacetKind,
        changes: list[FacetRuleChange],
        *,
        apply: bool = True,
    ) -> tuple[list[str], list[str], list[str], list[str]]:
        """按前后值把一次同步的规则恢复原状 (只动 origin=r18dev 的行): 新增的删掉, 修改的改回, 删掉的补回.

        规则现在的目标已不是那次写下的 (之后又被同步改过) 的不动. 返回 (删掉的, 改回的, 补回的, 没动的) 的来源名; ``apply`` 为假只算不写 (预演).
        """
        _check_kind(kind)
        deleted: list[str] = []
        restored: list[str] = []
        recreated: list[str] = []
        untouched: list[str] = []
        async with self._write_session() if apply else self._session() as session:
            if apply:
                await acquire_write_lock(session)
            rows = {
                r.source_name: r
                for r in (await session.exec(select(FacetRule).where(col(FacetRule.kind) == kind))).all()
            }
            now = _utcnow()
            # 同一个来源名一次同步里只会有一条记录; 按记录倒序恢复以防万一.
            for change in sorted(changes, key=lambda c: -(c.id or 0)):
                if change.change == "run":
                    continue
                name = change.source_name
                row = rows.get(name)
                if change.change == "added":
                    if (
                        row is not None
                        and row.origin == FacetRuleOrigin.R18DEV
                        and row.target_name == change.after_target
                    ):
                        deleted.append(name)
                        if apply:
                            await session.delete(row)
                            rows.pop(name)
                    else:
                        untouched.append(name)
                elif change.change == "changed":
                    if (
                        row is not None
                        and row.origin == FacetRuleOrigin.R18DEV
                        and row.target_name == change.after_target
                    ):
                        restored.append(name)
                        if apply:
                            row.target_name, row.evidence, row.updated_at = (
                                change.before_target,
                                change.before_evidence,
                                now,
                            )
                            row.source_key = match_key(name)
                            session.add(row)
                    else:
                        untouched.append(name)
                elif row is None:  # removed
                    recreated.append(name)
                    if apply:
                        session.add(
                            FacetRule(
                                kind=kind,
                                source_name=name,
                                action=FacetRuleAction.ALIAS,
                                target_name=change.before_target,
                                origin=FacetRuleOrigin.R18DEV,
                                evidence=change.before_evidence,
                                source_key=match_key(name),
                                created_at=now,
                                updated_at=now,
                            )
                        )
                else:
                    untouched.append(name)  # 之后这个来源名又有规则了 (别的同步或用户建的)
            if apply:
                await session.commit()
        return sorted(deleted), sorted(restored), sorted(recreated), sorted(untouched)

    async def list_reverts(self, kind: FacetKind | None = None) -> list[FacetNameRevert]:
        """撤销过的标记 (新的在前)."""
        async with self._session() as session:
            stmt = select(FacetNameRevert).order_by(col(FacetNameRevert.id).desc())
            if kind is not None:
                _check_kind(kind)
                stmt = stmt.where(col(FacetNameRevert.kind) == kind)
            return list((await session.exec(stmt)).all())

    async def reverted_name_keys(self, kind: FacetKind) -> set[str]:
        """这一类里撤销过的名字的比对键 (之后的同步跳过名字落在其中的牌子)."""
        _check_kind(kind)
        return {key for row in await self.list_reverts(kind) for key in row.name_keys}

    async def add_revert(self, kind: FacetKind, task_id: int | None, names: Collection[str]) -> FacetNameRevert:
        _check_kind(kind)
        ordered = sorted(set(names))
        row = FacetNameRevert(
            kind=kind,
            task_id=task_id,
            name_keys=sorted({match_key(n) for n in ordered}),
            names_sample=ordered[:50],
        )
        async with self._write_session() as session:
            await acquire_write_lock(session)
            session.add(row)
            await session.commit()
            await session.refresh(row)
        return row

    async def clear_revert(self, revert_id: int) -> bool:
        """清掉一个「撤销过」标记 (之后的同步重新按规则处理这些牌子); 没有这个标记返回 ``False``."""
        async with (
            self._write_session() as session,
            recording(  # (fork) 清掉的标记能在修改记录里放回
                session,
                kind="facet_name_revert_clear",
                title=f"清掉「撤销过」标记 #{revert_id}",
                action="delete",
            ) as rec,
        ):
            await acquire_write_lock(session)
            row = await session.get(FacetNameRevert, revert_id)
            if row is None:
                return False
            await rec.capture(str(FacetNameRevert.__tablename__), [revert_id])
            await session.delete(row)
            await rec.commit()
        return True
