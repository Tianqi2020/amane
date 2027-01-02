"""把同一系列在 MGStage 的一览并进 DMM 系列清单 (fork): 系列页按来源网站 (DMM / MGSTAGE) 多选显示.

检索键: 清单关联的本地系列名下影片里, MGStage 快照写的系列名加 ``_0`` (站点系列链接的写法); 取到的一览与本地影片或
DMM 一览至少有一部同号才认, 认下的键记在清单上 (``series_catalogs.mgstage_series``), 之后直接用.
本地影片一部 MGStage 快照都没有的清单不去 MGStage 找 (不为每个清单都多发请求).
一览不带发售日与片长: 只在 MGStage 有、DMM 没有的作品每次刷新至多补 ``DETAIL_LIMIT`` 部 (取详情页).
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

import structlog

from ..crawlers.models import SeriesWork
from ..crawlers.series_facets import WorkSource
from ..crawlers.series_numbers import is_variant_listing, normalize_works
from ..crawlers.work_number import canonical_number, repair_number
from ..db.repos import WorkDetailUpdate
from ..net.errors import SourceError

if TYPE_CHECKING:
    from ..crawlers.series import SeriesCatalogSource
    from ..db.models import SeriesCatalog
    from ..db.repository import Repository

logger = structlog.get_logger()

KEY_SUFFIX = "_0"
"""站点系列链接 ``series[]`` 参数值的后缀."""
MAX_KEY_PROBES = 3
"""一个清单最多试几个候选系列名."""
DETAIL_LIMIT = 300
"""每个清单每次刷新最多为几部作品取详情页补发售日; 按站点限速逐页取, 一次刷新补完一份大一览的积压."""
MAX_CONSECUTIVE_FAILURES = 3
"""连续这么多个清单请求 MGStage 失败就停下本次任务里的 MGStage 部分 (DMM 照常刷新)."""


@dataclass
class MgstageRun:
    """一次刷新任务里 MGStage 部分的累计."""

    merged: int = 0
    """并入了 MGStage 一览的清单数."""
    failed: int = 0
    new_works: int = 0
    details: int = 0
    consecutive_failures: int = 0

    @property
    def stopped(self) -> bool:
        return self.consecutive_failures >= MAX_CONSECUTIVE_FAILURES


@dataclass(frozen=True)
class _Fetched:
    key: str
    works: list[SeriesWork]


async def sync_mgstage(
    repo: Repository, source: SeriesCatalogSource, catalog: SeriesCatalog, dmm_numbers: set[str], run: MgstageRun
) -> list[SeriesWork]:
    """为一个清单并入 MGStage 一览, 返回只在 MGStage 有的作品 (规范番号, 交给图片缓存).

    失败只记日志与计数, 不影响 DMM 部分的刷新结果. ``dmm_numbers`` 是这次 DMM 一览的规范番号.
    """
    if catalog.id is None or not source.has_mgstage or run.stopped:
        return []
    try:
        fetched = await _fetch(repo, source, catalog, dmm_numbers)
    except SourceError as e:
        run.failed += 1
        run.consecutive_failures += 1
        logger.warning("mgstage series fetch failed", catalog_id=catalog.id, error=str(e))
        return []
    run.consecutive_failures = 0
    if fetched is None:
        return []
    if not fetched.works:
        # 认下过的键这次一部都没有: 多半是站点临时异常, 照单合并会把 MGStage 的作品全标成「来源已无」.
        logger.info("mgstage series empty", catalog_id=catalog.id, key=fetched.key)
        return []
    if catalog.mgstage_series != fetched.key:
        await repo.set_series_catalog_mgstage(catalog.id, fetched.key)
    run.new_works += await repo.apply_series_works(catalog.id, fetched.works, site=WorkSource.MGSTAGE)
    run.merged += 1
    run.details += await _fill_details(repo, source, catalog.id, fetched.works)
    return [work for work in normalize_works(fetched.works) if canonical_number(work.number) not in dmm_numbers]


async def _fetch(
    repo: Repository, source: SeriesCatalogSource, catalog: SeriesCatalog, dmm_numbers: set[str]
) -> _Fetched | None:
    """记过检索键就直接取; 否则按候选系列名逐个试, 与本地影片或 DMM 一览有同号的才认. 找不到返回 None."""
    assert catalog.id is not None
    if catalog.mgstage_series:
        return _Fetched(catalog.mgstage_series, await source.mgstage_works(catalog.mgstage_series))
    hints = await repo.series_catalog_mgstage_hints(catalog.id)
    known = hints.numbers | dmm_numbers
    for name in hints.names[:MAX_KEY_PROBES]:
        key = f"{name}{KEY_SUFFIX}"
        works = await source.mgstage_works(key)
        if any(canonical_number(repair_number(work.number)) in known for work in works):
            logger.info("mgstage series linked", catalog_id=catalog.id, key=key, works=len(works))
            return _Fetched(key, works)
    return None


async def _fill_details(repo: Repository, source: SeriesCatalogSource, catalog_id: int, works: list[SeriesWork]) -> int:
    """只在 MGStage 有、还没有发售日的作品取详情页补发售日 (配信开始日优先) 与片长; 返回补到的部数. 请求失败就停, 下次再补."""
    # 同号的几种商品 (``107SDJS-344`` 与特典版 ``107SDJS-344V``) 取普通商品的详情页.
    site_numbers: dict[str, str] = {}
    for work in sorted(works, key=lambda w: is_variant_listing(w.number, w.content_id, w.title), reverse=True):
        site_numbers[canonical_number(repair_number(work.number))] = work.number
    todo = await repo.list_mgstage_only_without_release(catalog_id, DETAIL_LIMIT)
    updates: list[WorkDetailUpdate] = []
    for row in todo:
        site_number = site_numbers.get(canonical_number(row.number))
        if site_number is None or row.id is None:
            continue
        try:
            detail = await source.mgstage_detail(site_number)
        except SourceError as e:
            logger.warning("mgstage detail failed", number=site_number, error=str(e))
            break
        if detail is None:
            continue
        release = detail.release_digital or detail.release
        updates.append(WorkDetailUpdate(work_id=row.id, release=release, runtime_mins=detail.runtime))
    await repo.save_series_work_details(updates)
    return sum(1 for item in updates if item.release)
