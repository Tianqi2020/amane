"""系列补全的来源: DMM GraphQL 为主, 本机 r18.dev 镜像补 DVD 行并免联网查系列 ID; 配信柜台没挂进系列的作品看通販柜台 (fork).

无状态; 与本地库的关联 (哪些系列要查、结果落到哪张清单) 在 ``handlers/series_refresh.py``.
"""

from collections.abc import Sequence

import structlog

from ..net.errors import FailureReason, SourceError
from .models import MediaMetadata, SeriesRef, SeriesWork
from .r18dev import R18Database, R18Repository, report_read_failure
from .r18dev.mapper import gallery_urls
from .r18dev.models import R18SeriesWork, R18WorkTraits
from .series_facts import WorkFact, WorkKey, work_facts
from .series_kinds import RELEVANT_CATEGORY_IDS
from .series_numbers import fill_gaps as _fill_gaps
from .series_numbers import listed_number, normalize_works
from .series_numbers import one_per_work as _one_per_work
from .series_twins import twin_works
from .sites.dmm import DmmCrawler
from .sites.dmm_cdn import HIGH_RES_CDN, PICS_CDN
from .sites.mgstage import MGStageCrawler
from .sites.mgstage_series import fetch_series_works, fetch_work_detail
from .work_number import canonical_number

logger = structlog.get_logger()


class SeriesLookupError(Exception):
    """(fork) 官方资料库这一步查失败 (和「查不到」分开). ``works`` 是其它来源已经取到的作品."""

    def __init__(self, step: str, works: Sequence[SeriesWork] = ()) -> None:
        super().__init__(f"官方资料库{step}没查成, 稍后再试")
        self.step = step
        self.works = list(works)


class SeriesCatalogSource:
    def __init__(
        self, dmm: DmmCrawler, r18_db: R18Database | None = None, mgstage: MGStageCrawler | None = None
    ) -> None:
        self._dmm = dmm
        self._r18_db = r18_db
        self._mgstage = mgstage

    @property
    def has_mgstage(self) -> bool:
        """(fork) 有 MGStage 爬虫实例."""
        return self._mgstage is not None

    async def mgstage_works(self, key: str) -> list[SeriesWork]:
        """(fork) MGStage 按检索键的系列一览 (站点番号写法); 爬虫不可用时为空. 请求失败抛 ``SourceError``."""
        return [] if self._mgstage is None else await fetch_series_works(self._mgstage, key)

    async def mgstage_detail(self, site_number: str) -> MediaMetadata | None:
        """(fork) MGStage 详情页 (取发售日与片长用); 爬虫不可用时为 None. 请求失败抛 ``SourceError``."""
        return None if self._mgstage is None else await fetch_work_detail(self._mgstage, site_number)

    async def r18_series(self, number: str) -> SeriesRef | None:
        """按番号在 r18 镜像里查系列; 镜像未配置或没有系列时返回 None. (fork) 查询失败抛 ``SeriesLookupError`` (和「没有系列」分开)."""
        if self._r18_db is None:
            return None
        try:
            async with self._r18_db.session() as session:
                named = await R18Repository(session).find_series(number)
        except Exception as e:
            logger.warning("r18 series lookup failed", number=number, exc_info=True)
            report_read_failure("从 r18 查系列", number, e)  # (fork)
            raise SeriesLookupError("系列查询") from e
        if named is None or named.id is None:
            return None
        return SeriesRef(id=str(named.id), name=named.name_ja or named.name_en or "")

    async def r18_maker_series(self, number: str) -> list[SeriesRef]:
        """(fork) 番号所属片商在 r18 镜像里的全部系列 (日文名); 镜像未配置时为空, 查询失败抛 ``SeriesLookupError``."""
        if self._r18_db is None:
            return []
        try:
            async with self._r18_db.session() as session:
                found = await R18Repository(session).list_maker_series(number)
        except Exception as e:
            logger.warning("r18 maker series lookup failed", number=number, exc_info=True)
            report_read_failure("从 r18 查片商系列列表", number, e)  # (fork)
            raise SeriesLookupError("片商系列列表查询") from e
        return [SeriesRef(id=str(s.id), name=s.name_ja) for s in found if s.id is not None and s.name_ja]

    async def dmm_series(self, content_id: str) -> SeriesRef | None:
        """配信 cid 所属系列, 联网 1 个请求. 请求失败抛 ``SourceError``."""
        return await self._dmm.series_of_content(content_id)

    async def dmm_mono_series(self, content_id: str) -> SeriesRef | None:
        """(fork) 通販商品所属系列, 联网 1 个请求; 配信柜台没把作品挂进系列时用. 请求失败抛 ``SourceError``."""
        return await self._dmm.mono_series_of(content_id)

    async def list_works(self, series_id: str) -> list[SeriesWork]:
        """系列全部作品. DMM 失败抛 ``SourceError``; r18 只补充, 失败不影响结果. 同番号以 DMM 的行为准.

        (fork) 官方资料库查失败抛 ``SeriesLookupError`` (带上 DMM 的作品), 调用方据此不改在列标记.
        (fork) 配信柜台一部都没有时改取通販柜台的系列一览 (只在通販挂了系列的作品). 通販系列页已被 DMM 删除 (404) 时以 r18 镜像的作品为准,
        镜像也没有才抛错; 403、超时、空白页是没取到, 不等于系列已删除, 照常抛错. DMM 给同一系列开了两个 ID 的, 另一个的作品也并进来 (``series_twins``).
        """
        rows = await self._dmm.series_works(series_id)
        removed: SourceError | None = None
        if not rows:
            try:
                rows = await self._dmm.mono_series_works(series_id)
            except SourceError as e:
                if e.reason is not FailureReason.NOT_FOUND:
                    raise
                removed = e
        works = _merge(rows)
        extras, failed = await self._r18_works(series_id)
        if removed is not None:
            if not extras:
                raise removed
            logger.info("series page removed, using r18 mirror", series_id=series_id, works=len(extras))
        for extra in extras:
            known = works.get(extra.number)
            works[extra.number] = extra if known is None else _fill_gaps(known, extra)
        found = [_landscape_cover(work) for work in _one_per_work(works).values()]
        if failed is not None:
            raise SeriesLookupError(failed, found)
        return found

    async def work_traits(self, content_ids: Sequence[str]) -> dict[str, R18WorkTraits] | None:
        """按 content_id 取 r18 镜像里的片长与种类判定用的分类; 镜像未配置返回 None (调用方按只有标题规则处理), 查询失败抛
        ``SeriesLookupError``."""
        if self._r18_db is None:
            return None
        try:
            async with self._r18_db.session() as session:
                return await R18Repository(session).work_traits(content_ids, sorted(RELEVANT_CATEGORY_IDS))
        except Exception as e:
            logger.warning("r18 work traits failed", exc_info=True)
            report_read_failure("从 r18 查片长与分类", "", e)  # (fork)
            raise SeriesLookupError("片长与分类查询") from e

    async def work_facts(self, keys: Sequence[WorkKey]) -> list[WorkFact]:
        """(fork) 按作品编号从 r18 镜像补片长、发售日、演员 (``series_facts.py``); 镜像未配置时为空, 查询失败抛 ``SeriesLookupError``."""
        if self._r18_db is None or not keys:
            return []
        try:
            async with self._r18_db.session() as session:
                rows = await R18Repository(session).work_products(
                    [k.content_id for k in keys if k.content_id], [k.number for k in keys]
                )
        except Exception as e:
            logger.warning("r18 work facts failed", exc_info=True)
            report_read_failure("从 r18 查作品资料", "", e)  # (fork)
            raise SeriesLookupError("作品资料查询") from e
        return work_facts(keys, rows)

    async def _r18_works(self, series_id: str) -> tuple[list[SeriesWork], str | None]:
        """(作品, 没查成的那一步)."""
        if self._r18_db is None or not series_id.isdecimal():
            return [], None
        try:
            async with self._r18_db.session() as session:
                rows = await R18Repository(session).list_series_works(int(series_id))
        except Exception as e:
            logger.warning("r18 series works failed", series_id=series_id, exc_info=True)
            report_read_failure("从 r18 查系列作品", series_id, e)  # (fork)
            return [], "作品查询"
        failed = None
        try:  # (fork) 分开查: 同名系列查不到时不连累本系列的作品
            async with self._r18_db.session() as session:
                rows = [*rows, *await twin_works(R18Repository(session), int(series_id))]
        except Exception as e:
            logger.warning("r18 twin series lookup failed", series_id=series_id, exc_info=True)
            report_read_failure("从 r18 查同名系列", series_id, e)  # (fork)
            failed = "同名系列查询"
        return list(_merge([_r18_work(row) for row in rows]).values()), failed


def _merge(works: list[SeriesWork]) -> dict[str, SeriesWork]:
    """番号规范化后去重 (同号的并法见 ``series_numbers.normalize_works``: 普通商品为准, 缺的字段由其余补)."""
    canon = [w.model_copy(update={"number": canonical_number(listed_number(w.number, w.content_id))}) for w in works]
    return {work.number: work for work in normalize_works(canon)}


def _r18_work(row: R18SeriesWork) -> SeriesWork:
    number = row.dvd_id or DmmCrawler.content_number(row.content_id, retail=row.service_code == "mono")
    gallery = gallery_urls(
        row.gallery_full_first, row.gallery_full_last, row.gallery_thumb_first, row.gallery_thumb_last
    )
    return SeriesWork(
        number=canonical_number(listed_number(number, row.content_id)),
        content_id=row.content_id,
        title=row.title_ja
        or row.title_en,  # (fork) 日文标题为空的行用英文标题: 空标题在系列页无从辨认, 种类与画面形态也无从判
        release=row.release_date.isoformat() if row.release_date else None,
        cover_url=_r18_cover(row.jacket_full_url or row.jacket_thumb_url),
        actors=row.actresses,  # (fork) DMM 一览不再列的作品只有 r18 这一行, 演员也从这里来
        still_sets=[gallery] if gallery else [],
    )


def _r18_cover(path: str | None) -> str | None:
    """dump 的封面不存域名与扩展名, 补全成可直接加载的地址 (与 ``r18dev/mapper.py`` 同规则)."""
    if not path:
        return None
    return path if path.startswith(("http://", "https://")) else f"{PICS_CDN}/{path}.jpg"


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
