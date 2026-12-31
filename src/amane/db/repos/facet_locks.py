"""(fork) 用户锁住的分类字段: 「统一写法」(改名 / 合并 / 别名 / 去重) 跳过它们 (要求清单 A-18).

锁住 = ``locked_fields`` 里且有用户证据 (``user_evidence_fields``). 程序自己加的锁不算.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import replace

from sqlalchemy import String, cast
from sqlalchemy import delete as sqla_delete
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..facet_rules import FacetFieldValues
from ..locked_skip_models import FacetLockedSkip
from ..models import FacetKind, Metadata, NfoFieldReview, NfoReviewStatus
from ..repo_types import FacetRename, MetadataFacetChange, user_evidence_fields
from .base import chunks  # (fork)

#: 分类种类 → 影片上的真值列 (也是锁集里的字段名).
FACET_LOCK_COLUMN: dict[FacetKind, str] = {
    FacetKind.ACTOR: "actors",
    FacetKind.DIRECTOR: "directors",
    FacetKind.TAG: "tags",
    FacetKind.STUDIO: "studio",
    FacetKind.PUBLISHER: "publisher",
    FacetKind.SERIES: "series",
}


async def user_locked_facets(session: AsyncSession, ids: Collection[int] | None = None) -> dict[int, set[str]]:
    """影片 id → 用户锁住的分类字段名; ``ids`` 省略时查全库. 没有这种锁的影片不在结果里."""
    query = select(Metadata.id, Metadata.locked_fields, Metadata.user_locked_fields, Metadata.field_sources).where(  # type: ignore[call-overload]
        cast(col(Metadata.locked_fields), String).not_in(["[]", "null"])
    )
    columns = set(FACET_LOCK_COLUMN.values())
    queries = (
        [query] if ids is None else [query.where(col(Metadata.id).in_(chunk)) for chunk in chunks(sorted(set(ids)))]
    )
    rows = [row for q in queries for row in (await session.exec(q)).all() if columns.intersection(row[1] or ())]
    if not rows:
        return {}
    manual: dict[int, list[str]] = {}
    for chunk in chunks([row[0] for row in rows]):
        reviews = select(col(NfoFieldReview.metadata_id), col(NfoFieldReview.field)).where(
            col(NfoFieldReview.status) == NfoReviewStatus.MANUAL, col(NfoFieldReview.metadata_id).in_(chunk)
        )
        for metadata_id, name in (await session.exec(reviews)).all():
            manual.setdefault(metadata_id, []).append(str(name))
    found: dict[int, set[str]] = {}
    for metadata_id, locked, user_locked, sources in rows:
        assert metadata_id is not None
        mine = columns.intersection(locked or ()) & user_evidence_fields(
            user_locked, sources, manual.get(metadata_id, [])
        )
        if mine:
            found[metadata_id] = mine
    return found


def keep_locked(before: FacetFieldValues, after: FacetFieldValues, locked: Collection[str]) -> FacetFieldValues:
    """``after`` 里把锁住的字段换回 ``before`` 的值."""
    if not locked:
        return after
    values = {name: getattr(before, name) for name in FACET_LOCK_COLUMN.values() if name in locked}
    return replace(after, **values)


async def record_locked_skips(
    session: AsyncSession,
    kind: FacetKind,
    blocked: Iterable[MetadataFacetChange],
    *,
    source: str,
    nfo_renames: Mapping[int, Sequence[FacetRename]] | None = None,
) -> None:
    """记下被锁挡下的改动 (``before`` 是现值, ``after`` 是本来要改成的值); 同一部片里碰到同样名字的旧记录由新的顶掉.

    ``nfo_renames``: 影片 id → 这一步本来要同步进 NFO 的改动; 没有的影片就是只改库.
    """
    for change in blocked:
        removed = [name for name in change.before if name not in change.after]
        added = [name for name in change.after if name not in change.before]
        if not removed and not added:
            continue
        query = select(FacetLockedSkip).where(
            col(FacetLockedSkip.metadata_id) == change.metadata_id, col(FacetLockedSkip.kind) == kind
        )
        for row in (await session.exec(query)).all():
            if set(removed) & set(row.removed) or (not removed and not row.removed and set(added) & set(row.added)):
                await session.delete(row)
        session.add(
            FacetLockedSkip(
                metadata_id=change.metadata_id,
                kind=kind,
                removed=removed,
                added=added,
                source=source,
                nfo_renames=[r.model_dump(mode="json") for r in (nfo_renames or {}).get(change.metadata_id, ())],
            )
        )
    await session.flush()


async def retarget_locked_skips(session: AsyncSession, kind: FacetKind, old: Collection[str], new: str) -> None:
    """库里 ``old`` 改名成 ``new`` 了: 记录里「换成 old」的跟着换成 new; 改回原样的记录删掉."""
    for row in (await session.exec(select(FacetLockedSkip).where(col(FacetLockedSkip.kind) == kind))).all():
        targets = {name for r in row.nfo_renames for name in (r["new"], *r.get("extra", ()))}
        if not (set(row.added) | targets) & set(old):
            continue
        added = list(dict.fromkeys(new if name in old else name for name in row.added))
        if row.added and set(added) == set(row.removed):
            await session.delete(row)
        else:
            row.added = added
            row.nfo_renames = [
                r
                | {"new": new if r["new"] in old else r["new"]}
                | {"extra": [new if name in old else name for name in r.get("extra", ())]}
                for r in row.nfo_renames
            ]
            session.add(row)
    await session.flush()


async def clear_locked_skips(
    session: AsyncSession, kind: FacetKind, source: str, ids: Collection[int] | None = None
) -> None:
    """``source`` 这一步按现值整个重算这些片之前, 先清掉它上次记的; ``ids`` 省略 = 全库重算."""
    if ids is None:
        await session.exec(
            sqla_delete(FacetLockedSkip).where(col(FacetLockedSkip.kind) == kind, col(FacetLockedSkip.source) == source)
        )
        return
    wanted = sorted(set(ids))
    for first in range(0, len(wanted), 500):
        await session.exec(
            sqla_delete(FacetLockedSkip).where(
                col(FacetLockedSkip.kind) == kind,
                col(FacetLockedSkip.source) == source,
                col(FacetLockedSkip.metadata_id).in_(wanted[first : first + 500]),
            )
        )
