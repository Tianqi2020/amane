"""(fork) 「锁住未改」: 用户锁住而「统一写法」没改的影片, 列出来, 用户确认后强行改 (要求清单 A-18).

两个来源合起来: 现在的分类规则、逐片结论与演员别名在内存里套一遍 (按需计算); 不写规则的那些改动挡下时记在
``facet_locked_skips`` (要换掉的名字还在现值里才算数).
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import NamedTuple

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...lineage.guard import annotate_cast_films, lineage_entry, paired_renames
from ...undo import recording
from ..facet_rules import RulesByKind, RulesBySource, facet_field_values, resolve_name
from ..locked_skip_models import FacetLockedSkip
from ..models import FacetKind, Metadata
from ..repo_types import FacetRename, MetadataFacetChange, _utcnow
from .base import RepositoryMixinBase, acquire_write_lock, chunks
from .facet_helpers import (
    LINK_FACETS,
    _adopted_link_names,
    _ensure_scalar_entities,
    _load_facet_values_by_ids,
    _rebuild_link_projections,
    _write_facet_values,
    apply_facet_rules_in_memory,
    clean_actor_names,
    load_all_rules,
)
from .facet_locks import (
    FACET_LOCK_COLUMN,
    clear_locked_skips,
    record_locked_skips,
    retarget_locked_skips,
    user_locked_facets,
)
from .metadata import name_probe

_LINK_TABLES = {
    FacetKind.ACTOR: "metadata_actors",
    FacetKind.DIRECTOR: "metadata_directors",
    FacetKind.TAG: "metadata_tags",
}


class _Pending(NamedTuple):
    number: str
    change: MetadataFacetChange
    nfo_renames: list[FacetRename]
    """强改后要同步进 NFO 的改动: 按规则算出来的照写; 来自挡下记录的只写那一步本来要同步的."""


async def _unified_names(
    session: AsyncSession, meta: Metadata, kind: FacetKind, rules_by_kind: RulesByKind
) -> list[str]:
    """不看用户锁时, 这部片这一分类现在会被统一成什么; 只读."""
    probe = name_probe(meta)
    if kind == FacetKind.ACTOR:
        probe.actors = await clean_actor_names(session, probe, None, rules_by_kind, dry_run=True)
    await apply_facet_rules_in_memory(session, probe, rules_by_kind, written=FACET_LOCK_COLUMN.values())
    return facet_field_values(probe).names(kind)


def _apply_skip(names: list[str], removed: list[str], added: list[str]) -> list[str]:
    """``names`` 里的 ``removed`` 换成 ``added`` (放在第一个被换掉的位置); 已经不在了就原样返回."""
    if not set(removed) <= set(names):
        return names
    if not removed:
        return [*names, *(name for name in added if name not in names)]
    at = min(names.index(name) for name in removed)
    head = [name for name in names[:at] if name not in removed]
    tail = [name for name in names[at:] if name not in removed]
    return [*head, *(name for name in added if name not in head and name not in tail), *tail]


def _diff_renames(kind: FacetKind, before: list[str], after: list[str]) -> list[FacetRename]:
    """``before`` → ``after`` 写成改名: 旧名依次对新名, 多出的旧名删掉, 多出的新名挂在最后一条上."""
    removed = [name for name in before if name not in after]
    added = [name for name in after if name not in before]
    renames = [FacetRename(kind=kind, old=old, new=added[n] if n < len(added) else "") for n, old in enumerate(removed)]
    if renames and len(added) > len(removed):  # 一个名字拆成几个
        renames[-1] = renames[-1].model_copy(update={"extra": added[len(removed) :]})
    return renames


def _skip_renames(skip: FacetLockedSkip, rules: RulesBySource) -> list[FacetRename]:
    """挡下记录里要同步进 NFO 的改动, 目标名套现在的规则."""
    out: list[FacetRename] = []
    for stored in skip.nfo_renames:
        rename = FacetRename.model_validate(stored)
        targets = (resolve_name(name, rules) for name in (rename.new, *rename.extra) if name)
        names = [name for name in targets if name]
        out.append(rename.model_copy(update={"new": names[0] if names else "", "extra": names[1:]}))
    return out


async def _pending(session: AsyncSession, kind: FacetKind, ids: Sequence[int] | None = None) -> list[_Pending]:
    """``before`` 是库里现值, ``after`` 是统一写法会改成的值."""
    column = FACET_LOCK_COLUMN[kind]
    locked = sorted(mid for mid, fields in (await user_locked_facets(session, ids)).items() if column in fields)
    if not locked:
        return []
    rules_by_kind = await load_all_rules(session)
    kind_rules = rules_by_kind.get(kind, {})
    out: list[_Pending] = []
    for chunk in chunks(locked):
        skips: dict[int, list[FacetLockedSkip]] = {}
        query = select(FacetLockedSkip).where(
            col(FacetLockedSkip.kind) == kind, col(FacetLockedSkip.metadata_id).in_(chunk)
        )
        for row in (await session.exec(query.order_by(col(FacetLockedSkip.id)))).all():
            skips.setdefault(row.metadata_id, []).append(row)
        for meta in (await session.exec(select(Metadata).where(col(Metadata.id).in_(chunk)))).all():
            assert meta.id is not None
            before = facet_field_values(meta).names(kind)
            unified = await _unified_names(session, meta, kind, rules_by_kind)
            after = unified
            renames = _diff_renames(kind, before, unified)
            for skip in skips.get(meta.id, ()):
                if not (set(skip.removed) <= set(before) and (skip.removed or not set(skip.added) <= set(before))):
                    continue  # 现值已经对不上
                # 挡下之后用户又改名 / 合并 / 屏蔽过目标名: 跟着现在的规则走
                resolved = (resolve_name(name, kind_rules) for name in skip.added)
                applied = _apply_skip(after, skip.removed, [name for name in resolved if name])
                if applied != after:
                    renames += _skip_renames(skip, kind_rules)
                after = applied
            if after != before:
                change = MetadataFacetChange(metadata_id=meta.id, before=before, after=after)
                out.append(_Pending(meta.number, change, renames))
    return sorted(out, key=lambda item: (item.number, item.change.metadata_id))


class LockedPendingRepoMixin(RepositoryMixinBase):
    async def list_locked_pending(self, kind: FacetKind) -> list[tuple[str, MetadataFacetChange]]:
        async with self._session() as session:
            return [(item.number, item.change) for item in await _pending(session, kind)]

    async def note_locked_skips(self, kind: FacetKind, blocked: Sequence[MetadataFacetChange], *, source: str) -> None:
        """仓库之外、不写 NFO 的步骤 (撤回片商名同步) 被锁挡下的改动记下来."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            await record_locked_skips(session, kind, blocked, source=source)
            await session.commit()

    async def retarget_locked_skips(self, kind: FacetKind, old: Collection[str], new: str) -> None:
        async with self._write_session() as session:
            await acquire_write_lock(session)
            await retarget_locked_skips(session, kind, old, new)
            await session.commit()

    async def clear_locked_skips(self, kind: FacetKind, source: str, ids: Collection[int] | None = None) -> None:
        async with self._write_session() as session:
            await acquire_write_lock(session)
            await clear_locked_skips(session, kind, source, ids)
            await session.commit()

    @lineage_entry("facet_rewrite", decided_by="user")
    async def apply_locked_pending(
        self,
        kind: FacetKind,
        confirmed: Sequence[MetadataFacetChange],
        *,
        batch: str | None = None,
        nfo_renames: dict[int, list[FacetRename]] | None = None,
    ) -> list[MetadataFacetChange]:
        """用户确认过的那些强行改 (锁本身不动); 返回实际改了的, 其中要同步进 NFO 的改动按影片 id 放进 ``nfo_renames``.

        只改确认时看到的改动: 库里的值或会改成的值已经变了的不改. 可在修改记录里撤销.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            now_pending = {
                item.change.metadata_id: item
                for item in await _pending(session, kind, [c.metadata_id for c in confirmed])
            }
            todo = {
                c.metadata_id: c
                for c in confirmed
                if c.metadata_id in now_pending and now_pending[c.metadata_id].change == c
            }
            if not todo:
                return []
            async with recording(
                session,
                kind="facet_locked_apply",
                title=f"强改锁住未改 ({len(todo)} 部)",
                action="apply_locked",
                batch=batch,
            ) as rec:
                await rec.capture_rows("metadata", "id", list(todo))
                if (link_table := _LINK_TABLES.get(kind)) is not None:
                    await rec.capture_rows(link_table, "metadata_id", list(todo))
                current = await _load_facet_values_by_ids(session, list(todo))
                rewrites = [(mid, current[mid], current[mid].with_names(kind, todo[mid].after)) for mid in todo]
                if kind == FacetKind.ACTOR:  # (fork, Q336)
                    await annotate_cast_films(
                        session, {mid: {"renames": paired_renames(c.before, c.after)} for mid, c in todo.items()}
                    )
                await _write_facet_values(session, rewrites, _utcnow())
                if kind in LINK_FACETS:
                    spec = LINK_FACETS[kind]
                    rows = [(mid, after.names(kind)) for mid, _before, after in rewrites]
                    await _rebuild_link_projections(
                        session, spec, rows, alias_names=await _adopted_link_names(session, spec, rows)
                    )
                await _ensure_scalar_entities(session, rewrites)
                await rec.commit()
        if nfo_renames is not None:
            nfo_renames.update({mid: now_pending[mid].nfo_renames for mid in todo if now_pending[mid].nfo_renames})
        return list(todo.values())
