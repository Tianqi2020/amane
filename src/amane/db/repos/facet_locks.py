"""(fork) 用户锁住的分类字段: 「统一写法」(改名 / 合并 / 别名 / 去重) 跳过它们 (要求清单 A-18).

锁住 = ``locked_fields`` 里且有用户证据 (``user_evidence_fields``). 程序自己加的锁不算.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import replace

from sqlalchemy import String, cast
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..facet_rules import FacetFieldValues
from ..models import FacetKind, Metadata, NfoFieldReview, NfoReviewStatus
from ..repo_types import user_evidence_fields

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
    if ids is not None:
        query = query.where(col(Metadata.id).in_(sorted(set(ids))))
    columns = set(FACET_LOCK_COLUMN.values())
    rows = [row for row in (await session.exec(query)).all() if columns.intersection(row[1] or ())]
    if not rows:
        return {}
    manual: dict[int, list[str]] = {}
    for metadata_id, name in (
        await session.exec(
            select(col(NfoFieldReview.metadata_id), col(NfoFieldReview.field)).where(
                col(NfoFieldReview.status) == NfoReviewStatus.MANUAL,
                col(NfoFieldReview.metadata_id).in_([row[0] for row in rows]),
            )
        )
    ).all():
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
