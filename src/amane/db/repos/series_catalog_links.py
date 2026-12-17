"""本地系列与清单关联的校验与清理 (fork): 联动作品错挂、0 部片的系列、指向已删系列 / 清单的关联, 以及系列合并时关联随目标走."""

from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Final

from sqlalchemy import delete as sqla_delete
from sqlalchemy import func
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...crawlers.series_link import is_foreign_link, names_related
from ..models import (
    Metadata,
    Series,
    SeriesCatalog,
    SeriesCatalogLink,
    SeriesCatalogWork,
    metadata_number_matches,
)
from ..repo_types import _utcnow

_SAMPLES: Final = 30
FOREIGN_LINK_ERROR: Final = "疑为联动作品"
"""联动作品错挂的结论记在关联的 ``error`` 开头; 带它的系列全量刷新时不再重复解析."""


@dataclass
class LinkPruneReport:
    """清理 (或预演) 的结果; ``removed`` 的键是原因, 值是该原因下受影响的关联数."""

    removed: dict[str, int] = field(default_factory=dict)
    samples: list[str] = field(default_factory=list)

    def add(self, reason: str, line: str) -> None:
        self.removed[reason] = self.removed.get(reason, 0) + 1
        if len(self.samples) < _SAMPLES:
            self.samples.append(f"{reason}: {line}")

    @property
    def total(self) -> int:
        return sum(self.removed.values())


REASON_MISSING_SERIES: Final = "series_missing"
REASON_MISSING_CATALOG: Final = "catalog_missing"
REASON_NO_FILMS: Final = "no_films"
REASON_FOREIGN: Final = "foreign"


async def foreign_reason(
    session: AsyncSession, series_name: str, dmm_series_id: str, dmm_name: str | None
) -> str | None:
    """本地系列 ``series_name`` 要关联 DMM 系列 ``dmm_series_id`` 时, 是联动作品错挂就返回原因, 否则 None."""
    catalog = (
        await session.exec(select(SeriesCatalog).where(col(SeriesCatalog.dmm_series_id) == dmm_series_id))
    ).first()
    catalog_name = catalog.name if catalog is not None else dmm_name
    if catalog is None or catalog_name is None:
        return None
    siblings = (
        await session.exec(
            select(Series.name)
            .join(SeriesCatalogLink, col(SeriesCatalogLink.series_id) == col(Series.id))
            .where(col(SeriesCatalogLink.catalog_id) == catalog.id)
        )
    ).all()
    if is_foreign_link(series_name, catalog_name, [n for n in siblings if n != series_name]):
        return f"{FOREIGN_LINK_ERROR}: 名字与 DMM 系列「{catalog_name}」对不上, 该清单另有名字对得上的本地系列"
    return None


async def prune_links(session: AsyncSession, *, dry_run: bool) -> LinkPruneReport:
    """清掉无效的关联; 联动作品错挂的改记为「未解析」 (留原因, 不再关联), 其余直接删除. 调用方持写锁并提交."""
    report = LinkPruneReport()
    links = list((await session.exec(select(SeriesCatalogLink))).all())
    series = {s.id: s.name for s in (await session.exec(select(Series))).all() if s.id is not None}
    catalogs = {c.id: c for c in (await session.exec(select(SeriesCatalog))).all() if c.id is not None}
    with_films = set(
        (await session.exec(select(col(Metadata.series)).where(col(Metadata.series).is_not(None)).distinct())).all()
    )
    drop: list[int] = []
    survivors: dict[int, list[SeriesCatalogLink]] = defaultdict(list)
    for link in links:
        name = series.get(link.series_id)
        if name is None:
            report.add(REASON_MISSING_SERIES, f"系列 {link.series_id}")
            drop.append(link.series_id)
        elif link.catalog_id is not None and link.catalog_id not in catalogs:
            report.add(REASON_MISSING_CATALOG, f"{name} -> 目录 {link.catalog_id}")
            drop.append(link.series_id)
        elif link.catalog_id is not None and name not in with_films:
            report.add(REASON_NO_FILMS, f"{name} -> 目录 {link.catalog_id}")
            drop.append(link.series_id)
        elif link.catalog_id is not None:
            survivors[link.catalog_id].append(link)
    demote: list[SeriesCatalogLink] = []
    for catalog_id, group in survivors.items():
        if len(group) < 2:
            continue
        catalog = catalogs[catalog_id]
        for link in group:
            others = [series[o.series_id] for o in group if o is not link]
            if is_foreign_link(series[link.series_id], catalog.name, others):
                report.add(REASON_FOREIGN, f"{series[link.series_id]} -> 目录 {catalog_id} {catalog.name}")
                demote.append(link)
    if dry_run:
        return report
    for chunk_start in range(0, len(drop), 500):
        await session.exec(
            sqla_delete(SeriesCatalogLink).where(
                col(SeriesCatalogLink.series_id).in_(drop[chunk_start : chunk_start + 500])
            )
        )
    for link in demote:
        catalog_name = catalogs[link.catalog_id].name if link.catalog_id in catalogs else ""
        link.catalog_id = None
        link.error = f"{FOREIGN_LINK_ERROR}: 名字与 DMM 系列「{catalog_name}」对不上, 该清单另有名字对得上的本地系列"
        link.checked_at = _utcnow()
        session.add(link)
    await session.flush()
    return report


async def carry_links_on_merge(session: AsyncSession, target_id: int, source_ids: Collection[int]) -> None:
    """系列合并: 目标没有清单关联时沿用来源里已解析的一条, 再删掉来源的关联, 不留重复关联."""
    target = await session.get(SeriesCatalogLink, target_id)
    if target is None or target.catalog_id is None:
        sources = (
            await session.exec(
                select(SeriesCatalogLink)
                .where(
                    col(SeriesCatalogLink.series_id).in_(list(source_ids)),
                    col(SeriesCatalogLink.catalog_id).is_not(None),
                )
                .order_by(col(SeriesCatalogLink.series_id))
            )
        ).all()
        if sources:
            if target is None:
                target = SeriesCatalogLink(series_id=target_id)
            target.catalog_id = sources[0].catalog_id
            target.error = None
            target.checked_at = _utcnow()
            session.add(target)
    await session.flush()
    await session.exec(sqla_delete(SeriesCatalogLink).where(col(SeriesCatalogLink.series_id).in_(list(source_ids))))


MIN_FILM_MATCHES: Final = 2
"""按本地影片反查清单时, 至少要有这么多部本地影片出现在同一个清单里 (一部只能算巧合, 联动作品常常只有一部)."""
FILM_SHARE: Final = 0.5
"""名字与清单对得上时, 本地影片落在该清单里的比例至少这么多; 名字对不上要 ``FILM_SHARE_UNRELATED`` 与 ``MIN_FILM_MATCHES_UNRELATED`` 部."""
FILM_SHARE_UNRELATED: Final = 0.8
MIN_FILM_MATCHES_UNRELATED: Final = 3
LEAD_FACTOR: Final = 2
"""第一名的命中部数至少是第二名的这么多倍, 否则不定 (影片分散在几个清单里, 不知道属于哪个)."""


@dataclass(frozen=True)
class FilmCatalogMatch:
    catalog_id: int
    dmm_series_id: str
    name: str
    matched: int
    films: int


async def catalog_by_films(session: AsyncSession, series_name: str) -> FilmCatalogMatch | None:
    """本地系列按名字解析不出 DMM 系列 ID 时, 用它的本地影片反查: 影片的番号大多出现在哪个清单的作品里.

    门槛: 命中不少于 ``MIN_FILM_MATCHES`` 部且占本地影片的 ``FILM_SHARE`` 以上, 并且是第二名的 ``LEAD_FACTOR`` 倍以上;
    系列名与清单名对不上的要求更严 (``MIN_FILM_MATCHES_UNRELATED`` 部、``FILM_SHARE_UNRELATED``), 并且不能是联动作品错挂 (``foreign_reason``).
    """
    films = (
        await session.exec(select(func.count()).select_from(Metadata).where(col(Metadata.series) == series_name))
    ).one()
    if not films:
        return None
    rows = (
        await session.exec(
            select(col(SeriesCatalogWork.catalog_id), func.count(func.distinct(col(Metadata.id))))
            .join(Metadata, metadata_number_matches(col(SeriesCatalogWork.number)))
            .where(col(Metadata.series) == series_name)
            .group_by(col(SeriesCatalogWork.catalog_id))
        )
    ).all()
    ranked = sorted(((int(c), int(n)) for c, n in rows), key=lambda item: -item[1])
    if not ranked:
        return None
    best_id, matched = ranked[0]
    runner_up = ranked[1][1] if len(ranked) > 1 else 0
    catalog = await session.get(SeriesCatalog, best_id)
    if catalog is None or matched < MIN_FILM_MATCHES or matched < runner_up * LEAD_FACTOR:
        return None
    share = matched / films
    related = names_related(series_name, catalog.name)
    if related and share < FILM_SHARE:
        return None
    if not related and (share < FILM_SHARE_UNRELATED or matched < MIN_FILM_MATCHES_UNRELATED):
        return None
    if await foreign_reason(session, series_name, catalog.dmm_series_id, catalog.name) is not None:
        return None
    return FilmCatalogMatch(best_id, catalog.dmm_series_id, catalog.name, matched, int(films))
