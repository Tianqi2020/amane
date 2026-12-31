"""(fork, 12-21 系列门槛) 系列状态: 系列实体上的 ``activated_at``.

规则 (用户 12-21): 影片有合规的系列名就在项目里记成系列; 本库没弃置的影片 (同一部的多个文件算 1 部, 各库合计) >= 2 部时系列「激活」,
NFO 写系列、整理去向系列库; 只有 1 部时「未成系列」, 项目里照常显示, NFO 不写系列、整理按单集处理. 激活后不降级: ``activated_at`` 只写一次、不清空.

部数一律用查询算, 不存死数. 写入时机: 影片写库 (``sync_metadata_facets``)、分类治理改写系列名 (合并 / 改名 / 规则改派, ``facet_helpers`` 的两个写真值入口)、
弃置 / 取消弃置落库时记下涉及的系列名 (``note_series``), 提交前钩子 (``repos/tasks.py::_enqueue_created_actors``) 对它们做 ``activate_due``, 与写入同一事务;
启动时 ``backfill_activation`` 补算存量. 合并 / 改派时目标继承来源的激活时间 (``carry_activation``, 取较早的), 否则激活过的系列一合并就降级.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import func
from sqlmodel import col, select

from ..live_setting import live
from .models import Metadata, Series
from .repo_types import _utcnow

if TYPE_CHECKING:
    from sqlmodel.ext.asyncio.session import AsyncSession

__all__ = [
    "MIN_FILMS",
    "SERIES_INHERITED_KEY",
    "SERIES_TOUCHED_KEY",
    "Activation",
    "BackfillResult",
    "activate_due",
    "backfill_activation",
    "carry_activation",
    "is_active",
    "note_series",
]

MIN_FILMS = 2
"""系列激活的门槛: 没弃置的影片数."""
SERIES_TOUCHED_KEY = "series_touched_names"
"""写会话 ``info`` 里本事务涉及的系列名 (``set[str]``): 提交前钩子据此判断激活."""
SERIES_INHERITED_KEY = "series_inherited_names"
"""写会话 ``info`` 里本事务因合并 / 改派继承了激活时间、之前没激活的系列名 (``set[str]``): 提交前钩子给它们名下的片排 NFO 过期检查."""


@dataclass(frozen=True, slots=True)
class Activation:
    """本次从未激活变成激活的系列: 名字与它下面没弃置的影片 id (排 NFO 过期检查用)."""

    name: str
    metadata_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class BackfillResult:
    newly_activated: int
    total_activated: int
    total_inactive: int
    """没激活、且下面至少有 1 部没弃置的影片的系列 (「1 部, 未成系列」)."""


def note_series(session: AsyncSession, names: Iterable[str | None]) -> None:
    """记下本事务涉及的系列名 (影片写库、弃置、取消弃置); 提交前由钩子判断是否激活."""
    wanted = {name.strip() for name in names if name and name.strip()}
    if wanted:
        session.info.setdefault(SERIES_TOUCHED_KEY, set()).update(wanted)


async def is_active(session: AsyncSession, name: str | None) -> bool:
    """这个系列名对应的系列实体已激活."""
    if not name or not name.strip():
        return False
    stamp = (await session.exec(select(col(Series.activated_at)).where(col(Series.name) == name.strip()))).first()
    return stamp is not None


async def active_names(session: AsyncSession) -> frozenset[str]:
    """全部已激活的系列名 (整库推演用, 口径同 ``is_active``)."""
    stmt = select(col(Series.name)).where(col(Series.activated_at).is_not(None))
    return frozenset((await session.exec(stmt)).all())


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def carry_activation(session: AsyncSession, target: Series, sources: Iterable[Series]) -> None:
    """系列 ``sources`` 并进 (或被规则改派到) ``target``: 激活只升不降, 目标取各方里最早的激活时间; 都没激活的不动.
    目标原来没激活的记进会话, 提交前钩子当作「从未激活变成激活」处理."""
    stamps = [s.activated_at for s in (target, *sources) if s.activated_at is not None]
    if not stamps:
        return
    if target.activated_at is None:
        session.info.setdefault(SERIES_INHERITED_KEY, set()).add(target.name)
    target.activated_at = min(stamps, key=_aware)
    session.add(target)


async def _live_film_ids(session: AsyncSession, name: str) -> tuple[int, ...]:
    rows = await session.exec(
        select(col(Metadata.id))
        .where(col(Metadata.series) == name, col(Metadata.discarded_at).is_(None))
        .order_by(col(Metadata.id))
    )
    return tuple(i for i in rows.all() if i is not None)


async def activate_due(
    session: AsyncSession, names: Collection[str], inherited: Collection[str] = ()
) -> list[Activation]:
    """``names`` 里还没激活、且没弃置的影片已有 >= ``MIN_FILMS`` 部的系列写 ``activated_at`` (只写一次); 返回这次新激活的.
    ``inherited``: 本事务里已由 ``carry_activation`` 写好激活时间的, 只要名下有片就一并返回."""
    out = [Activation(name, ids) for name in sorted(inherited) if (ids := await _live_film_ids(session, name))]
    for name in sorted(names):
        row = (
            await session.exec(select(Series).where(col(Series.name) == name, col(Series.activated_at).is_(None)))
        ).first()
        if row is None:
            continue
        ids = await _live_film_ids(session, name)
        if len(ids) < live("series_shelf.min_films", MIN_FILMS):
            continue
        row.activated_at = _utcnow()
        session.add(row)
        out.append(Activation(name, ids))
    if out:
        await session.flush()
    return out


async def backfill_activation(session: AsyncSession) -> BackfillResult:
    """补算存量: 所有没激活、没弃置的影片 >= ``MIN_FILMS`` 部的系列写 ``activated_at``. 已激活的不动 (只升不降). 调用方提交."""
    counts = dict(
        (
            await session.exec(
                select(col(Metadata.series), func.count())
                .where(col(Metadata.series).is_not(None), col(Metadata.discarded_at).is_(None))
                .group_by(col(Metadata.series))
            )
        ).all()
    )
    rows = (await session.exec(select(Series))).all()
    now = _utcnow()
    newly = 0
    activated = 0
    inactive = 0
    for row in rows:
        films = int(counts.get(row.name, 0))
        if row.activated_at is None and films >= live("series_shelf.min_films", MIN_FILMS):
            row.activated_at = now
            session.add(row)
            newly += 1
        if row.activated_at is not None:
            activated += 1
        elif films >= 1:
            inactive += 1
    await session.flush()
    return BackfillResult(newly, activated, inactive)
