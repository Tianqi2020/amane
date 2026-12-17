"""系列补全的来源: DMM GraphQL 为主, 本机 r18.dev 镜像补 DVD 行并免联网查系列 ID.

无状态; 与本地库的关联 (哪些系列要查、结果落到哪张清单) 在 ``handlers/series_refresh.py``.
"""

from collections.abc import Sequence

import structlog

from .models import SeriesRef, SeriesWork
from .r18dev import R18Database, R18Repository
from .r18dev.mapper import gallery_urls
from .r18dev.models import R18SeriesWork, R18WorkTraits
from .series_kinds import RELEVANT_CATEGORY_IDS
from .sites.dmm import DmmCrawler
from .sites.dmm_cdn import HIGH_RES_CDN, PICS_CDN
from .work_number import canonical_number

logger = structlog.get_logger()


class SeriesCatalogSource:
    def __init__(self, dmm: DmmCrawler, r18_db: R18Database | None = None) -> None:
        self._dmm = dmm
        self._r18_db = r18_db

    async def r18_series(self, number: str) -> SeriesRef | None:
        """按番号在 r18 镜像里查系列; 镜像未配置、查询失败或没有系列时返回 None, 不抛错."""
        if self._r18_db is None:
            return None
        try:
            async with self._r18_db.session() as session:
                named = await R18Repository(session).find_series(number)
        except Exception:
            logger.warning("r18 series lookup failed", number=number, exc_info=True)
            return None
        if named is None or named.id is None:
            return None
        return SeriesRef(id=str(named.id), name=named.name_ja or named.name_en or "")

    async def dmm_series(self, content_id: str) -> SeriesRef | None:
        """配信 cid 所属系列, 联网 1 个请求. 请求失败抛 ``SourceError``."""
        return await self._dmm.series_of_content(content_id)

    async def list_works(self, series_id: str) -> list[SeriesWork]:
        """系列全部作品. DMM 失败抛 ``SourceError``; r18 只补充, 失败不影响结果. 同番号以 DMM 的行为准."""
        works = _merge(await self._dmm.series_works(series_id))
        for extra in await self._r18_works(series_id):
            known = works.get(extra.number)
            works[extra.number] = extra if known is None else _fill_gaps(known, extra)
        return [_landscape_cover(work) for work in works.values()]

    async def work_traits(self, content_ids: Sequence[str]) -> dict[str, R18WorkTraits] | None:
        """按 content_id 取 r18 镜像里的片长与种类判定用的分类; 镜像未配置或查询失败返回 None (调用方按只有标题规则处理), 不抛错."""
        if self._r18_db is None:
            return None
        try:
            async with self._r18_db.session() as session:
                return await R18Repository(session).work_traits(content_ids, sorted(RELEVANT_CATEGORY_IDS))
        except Exception:
            logger.warning("r18 work traits failed", exc_info=True)
            return None

    async def _r18_works(self, series_id: str) -> list[SeriesWork]:
        if self._r18_db is None or not series_id.isdecimal():
            return []
        try:
            async with self._r18_db.session() as session:
                rows = await R18Repository(session).list_series_works(int(series_id))
        except Exception:
            logger.warning("r18 series works failed", series_id=series_id, exc_info=True)
            return []
        return list(_merge([_r18_work(row) for row in rows]).values())


def _merge(works: list[SeriesWork]) -> dict[str, SeriesWork]:
    """番号规范化后去重; 同番号先出现的行为准, 缺的字段由后出现的补."""
    merged: dict[str, SeriesWork] = {}
    for work in works:
        number = canonical_number(work.number)
        work = work.model_copy(update={"number": number})
        known = merged.get(number)
        merged[number] = work if known is None else _fill_gaps(known, work)
    return merged


def _r18_work(row: R18SeriesWork) -> SeriesWork:
    number = row.dvd_id or DmmCrawler.content_number(row.content_id, retail=row.service_code == "mono")
    gallery = gallery_urls(
        row.gallery_full_first, row.gallery_full_last, row.gallery_thumb_first, row.gallery_thumb_last
    )
    return SeriesWork(
        number=canonical_number(number),
        content_id=row.content_id,
        title=row.title_ja,
        release=row.release_date.isoformat() if row.release_date else None,
        cover_url=_r18_cover(row.jacket_full_url or row.jacket_thumb_url),
        still_sets=[gallery] if gallery else [],
    )


def _r18_cover(path: str | None) -> str | None:
    """dump 的封面不存域名与扩展名, 补全成可直接加载的地址 (与 ``r18dev/mapper.py`` 同规则)."""
    if not path:
        return None
    return path if path.startswith(("http://", "https://")) else f"{PICS_CDN}/{path}.jpg"


def _fill_gaps(primary: SeriesWork, other: SeriesWork) -> SeriesWork:
    """``primary`` 缺的字段用 ``other`` 补; 封面与剧照候选两边合并 (``primary`` 的在前), 给图片缓存逐个试."""
    covers = [*primary.covers(), *other.covers()]
    return primary.model_copy(
        update={
            "content_id": primary.content_id or other.content_id,
            "title": primary.title or other.title,
            "release": primary.release or other.release,
            "cover_url": primary.cover_url or other.cover_url,
            "actors": primary.actors or other.actors,
            "cover_candidates": list(dict.fromkeys(covers)),
            "still_sets": [*primary.still_sets, *(s for s in other.still_sets if s not in primary.still_sets)],
        }
    )


def _landscape_cover(work: SeriesWork) -> SeriesWork:
    """封面候选里的 ``ps.jpg`` (竖版 147x200 预览小图, 通贩条目常只给这一张) 换成同目录的 ``pl.jpg`` 横版封面, 不留 ps (同 ``dmm_cdn`` 口径). (fork)"""
    covers = [_ps_to_pl(url) for url in work.covers()]
    return work.model_copy(
        update={"cover_url": covers[0] if covers else None, "cover_candidates": list(dict.fromkeys(covers[1:]))}
    )


def _ps_to_pl(url: str) -> str:
    """只改 DMM 两个图床上的地址; 别的站的 ``ps.jpg`` 不一定是同一种预览小图, 原样不动."""
    if url.endswith("ps.jpg") and url.startswith((f"{PICS_CDN}/", f"{HIGH_RES_CDN}/")):
        return f"{url.removesuffix('ps.jpg')}pl.jpg"
    return url
