"""(fork) 片库里归在某系列、但网站的系列一览没列出的影片.

DMM 会漏把个别影片挂进系列, 只看一览的话, 影片页写着这个系列, 系列页却找不到它. 这里按影片自己的 ``series`` 现算出这些影片,
并进系列页与总览的作品里显示. 只供读取, 不落库: 一览仍只记网站给出的作品, 之后网站补列了就自动归回一览.

返回的作品没有 ``id`` (``is_unlisted``), 因此不能改种类, 也不属于任何一个来源网站.
"""

from collections.abc import Collection, Mapping

import structlog
from sqlalchemy import case, func
from sqlalchemy import select as sa_select
from sqlmodel import col, exists, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..models import (
    MediaFile,
    Metadata,
    Series,
    SeriesCatalogLink,
    SeriesCatalogWork,
    SeriesWorkStatus,
)

__all__ = ["is_unlisted", "site_listing", "unlisted_works"]

logger = structlog.get_logger()

# 标题优先取 DMM / r18 快照的日文原题, 与一览的作品一致: 画面形态与发行形态都靠原题上的标记判.
_SOURCE_TITLES = ("$.dmm.title", '$."r18dev:jp".title')


def is_unlisted(work: SeriesCatalogWork) -> bool:
    """是片库按系列补进来的, 不是网站一览里的作品."""
    return work.id is None


def site_listing(work: SeriesCatalogWork) -> Mapping[str, bool] | None:
    """作品的 ``listed_on``; 一览里没有的影片为 ``None`` (不受来源网站筛选)."""
    return None if is_unlisted(work) else work.listed_on


async def unlisted_works(
    session: AsyncSession, catalog_ids: Collection[int] | None = None
) -> dict[int, list[tuple[SeriesCatalogWork, str]]]:
    """各清单 (缺省全部) 关联的本地系列名下、清单里没有的影片, 与它的本地状态; 没有这种影片的清单不列.

    番号大小写不敏感; 同号的几个兄弟条目并成一行, 状态取最好的. 已弃置的影片照列, 与一览里的作品同口径."""
    listed = exists(
        select(col(SeriesCatalogWork.id)).where(
            col(SeriesCatalogWork.catalog_id) == col(SeriesCatalogLink.catalog_id),
            col(SeriesCatalogWork.number) == func.upper(col(Metadata.number)),
        )
    )
    has_file = exists(select(col(MediaFile.id)).where(col(MediaFile.metadata_id) == col(Metadata.id)))
    stmt = (
        sa_select(
            col(SeriesCatalogLink.catalog_id),
            func.upper(col(Metadata.number)),
            func.coalesce(
                *(func.json_extract(col(Metadata.raw), path) for path in _SOURCE_TITLES), col(Metadata.title)
            ),
            col(Metadata.release),
            col(Metadata.actors),
            case((has_file, SeriesWorkStatus.OWNED.value), else_=SeriesWorkStatus.METADATA_ONLY.value),
        )
        .join(Series, col(Series.id) == col(SeriesCatalogLink.series_id))
        .join(Metadata, col(Metadata.series) == col(Series.name))
        .where(col(SeriesCatalogLink.catalog_id).is_not(None), ~listed)
        .order_by(col(Metadata.id))
    )
    if catalog_ids is not None:
        stmt = stmt.where(col(SeriesCatalogLink.catalog_id).in_(list(catalog_ids)))
    found: dict[int, dict[str, tuple[SeriesCatalogWork, str]]] = {}
    try:
        conn = await session.connection()
        rows = (await conn.execute(stmt)).all()
    except Exception as e:
        logger.warning("series unlisted films query failed", catalogs=catalog_ids and len(catalog_ids), error=str(e))
        raise
    for catalog_id, number, title, release, actors, status in rows:
        if catalog_id is None:
            continue
        films = found.setdefault(catalog_id, {})
        kept = films.get(number)
        if kept is None:
            work = SeriesCatalogWork(
                catalog_id=catalog_id,
                number=number,
                title=title,
                release=release,
                actors=list(actors or []),
                in_source=False,
            )
            films[number] = (work, status)
        elif status == SeriesWorkStatus.OWNED.value:
            films[number] = (kept[0], status)
    if found:
        logger.info(
            "series unlisted films merged",
            catalogs_queried="all" if catalog_ids is None else len(catalog_ids),
            catalogs=len(found),
            rows=len(rows),
            films=sum(len(films) for films in found.values()),
        )
    return {catalog_id: list(films.values()) for catalog_id, films in found.items()}
