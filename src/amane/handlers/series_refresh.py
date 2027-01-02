"""刷新系列作品清单: 为本地系列解析 DMM 系列 ID, 再把系列全部作品合并进清单.

读写清单表, 并把作品的封面与剧照缓存到数据目录 (``media/series_catalog_cache.py``, 页面不再外链加载);
不刮削、不动媒体库文件; 缺片是否刮削由用户在界面上点.
"""

import asyncio
import random
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog

from .. import task_issues  # (fork)
from ..aggregate.stale import current_sources
from ..config.manager import SeriesCatalogConfig, SeriesImageDownload, SeriesImageInterval
from ..crawlers.editions import image_cid, parse_cid
from ..crawlers.models import SeriesRef as SourceSeries
from ..crawlers.series import SeriesLookupError  # (fork)
from ..crawlers.series_dvd_covers import dvd_cover_candidates
from ..db.models import Metadata, TaskErrorKind
from ..db.repos import LinkPruneReport, SeriesRef
from ..db.repos.series_namesakes import is_named, same_series_name
from ..enums import SiteName
from ..net.errors import FailureReason, SourceError
from ..net.reason_text import describe_source_error  # (fork)
from .models import SeriesRefreshPayload, SeriesRefreshResult
from .protocol import RetryPlan, TaskHandler, TaskResult
from .series_classify import ClassifyReport, SeriesKindClassifier
from .series_link_check import recheck_links
from .series_mgstage import MgstageRun, sync_mgstage
from .series_official_names import named_like, unresolved_reason

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator, Sequence

    from ..crawlers.factory import CrawlerFactory
    from ..crawlers.models import SeriesWork
    from ..crawlers.series import SeriesCatalogSource
    from ..db.repository import Repository
    from ..media.series_catalog_cache import SeriesCatalogImageCache

logger = structlog.get_logger()

__all__ = ["SeriesRefreshHandler"]

_PROBE_FILMS = 5
"""解析一个系列时最多取名下几部影片做线索."""
_DMM_LOOKUPS = 3
"""解析一个系列时最多为几部影片联网查 DMM; r18 镜像不联网, 不受此限."""
_DMM_MONO_LOOKUPS = 4
"""(fork) 配信柜台查不到时, 最多联网看几次 DMM 通販商品页 (一部影片可能要试图片编号与去掉后缀的编号两次)."""
_MAX_CONSECUTIVE_FAILURES = 5
"""连续这么多次请求失败就中止本次任务, 免得网络不通时逐个系列等超时."""

_MAX_CONSECUTIVE_IMAGE_FAILURES = 5
"""连续这么多部作品临时下不到封面 (连接 / 超时 / 5xx) 就停止本次任务的下图, 免得网络不通时逐部试遍所有候选; 下次刷新再补."""

_DMM_CID_RE = re.compile(r"(?:cid|id)=([^/&?]+)")
_RAW_SERIES_SITES = (SiteName.DMM, SiteName.R18DEV)


@dataclass
class _Run:
    resolved: int = 0
    unresolved: int = 0
    refreshed: int = 0
    failed: int = 0
    failed_catalogs: list[int] = field(default_factory=list)  # (fork)
    new_works: int = 0
    images_cached: int = 0
    images_not_found: int = 0
    consecutive_failures: int = 0
    warnings: list[str] = field(default_factory=list)  # (fork) 没查成 / 没做成的步骤
    image_errors: int = 0  # (fork) 下图出错的作品数
    image_failures: int = 0
    """连续临时下不到封面 (``failed``) 的作品数; 下到或确定没有就清零."""
    classified: ClassifyReport = field(default_factory=ClassifyReport)
    """各清单作品分类结果的累计."""
    pruned: LinkPruneReport = field(default_factory=LinkPruneReport)
    """本次清理掉的无效系列-清单关联."""
    mgstage: MgstageRun = field(default_factory=MgstageRun)
    """(fork) 并入 MGStage 一览的累计."""
    pacing: SeriesCatalogConfig = field(default_factory=SeriesCatalogConfig)
    """(fork) 各网站下图的节奏, 任务开始时取一次."""

    @property
    def aborted(self) -> bool:
        return self.consecutive_failures >= _MAX_CONSECUTIVE_FAILURES

    @property
    def images_stopped(self) -> bool:
        return self.image_failures >= _MAX_CONSECUTIVE_IMAGE_FAILURES


def _same_series(snapshot: dict[str, Any], film: Metadata) -> bool:
    """(fork) 快照给的系列名就是库里这个系列 (``same_series_name``, 或按片商分开存的同名系列)."""
    name = snapshot.get("series")
    return isinstance(name, str) and (same_series_name(name, film.series) or is_named(film.series, name, film.studio))


def _raw_series_id(film: Metadata) -> str | None:
    """刮削时记进来源快照的 DMM 系列 ID; 该字段只有新刮的片才有.

    系列 ID 必须与库里的系列名同源: 只取「给出这个系列名」的快照里的 ID (被排除 / 定不下 / 存疑的站不在 ``current_sources`` 里),
    系列名的来源站优先; 快照给的系列名与库里的不是同一个, 它的 ID 就是别的系列的, 不取.
    """
    sources = current_sources(film.raw)
    chosen = (film.field_sources or {}).get("series")
    order = [chosen.split(":", 1)[0]] if chosen else []
    for site in (*order, *_RAW_SERIES_SITES):
        # (fork) 多语言来源的快照按语言分开存 (``r18dev:jp``)
        for snapshot in (snap for key, snap in sources.items() if key.split(":", 1)[0] == site):
            value = snapshot.get("series_id")
            if isinstance(value, str) and value and _same_series(snapshot, film):
                return value
    return None


def _dmm_content_id(film: Metadata) -> str | None:
    """条目来源链接里的 DMM 配信 cid; 通販等其它分类的链接没有系列信息, 不取."""
    url = film.source_urls.get(SiteName.DMM, "")
    if "video.dmm.co.jp" not in url and "/digital/" not in url:
        return None
    match = _DMM_CID_RE.search(url)
    return match.group(1).lower() if match else None


def _dmm_mono_cids(film: Metadata) -> list[str]:
    """(fork) 系列名是 DMM 通販页给的 (DMM 快照有这个系列名而没有系列 ID) 时, 依次去试的通販商品编号; 否则为空.

    来源链接是通販页就取它的 cid; 配信页与通販页合并的快照只留配信链接, 改取封面图所在的通販商品目录.
    图片目录常比商品页多一个后缀 (商品页 ``htms114`` 的图在 ``htms114so/`` 下), 带后缀的再试去掉后缀的.
    """
    snapshot: dict[str, Any] = current_sources(film.raw).get(SiteName.DMM, {})
    if not _same_series(snapshot, film) or snapshot.get("series_id"):
        return []
    found: list[str] = []
    url = film.source_urls.get(SiteName.DMM, "")
    if "/mono/" in url and (match := _DMM_CID_RE.search(url)) is not None:
        found.append(match.group(1).lower())
    thumbs = snapshot.get("thumb_urls")
    found.extend(
        cid
        for image in (thumbs if isinstance(thumbs, list) else [])
        if isinstance(image, str) and "/mono/" in image and (cid := image_cid(image)) is not None
    )
    out: list[str] = []
    for cid in found:
        parts = parse_cid(cid)
        for candidate in (cid, cid[: -len(parts.suffix)] if parts is not None and parts.suffix else None):
            if candidate and candidate not in out:
                out.append(candidate)
    return out


def image_pause(
    pace: SeriesImageDownload, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
) -> Callable[[], Awaitable[None]] | None:
    """(fork) 每张图下载前的等待: 固定秒数, 或在下限与上限之间均匀随机; 不用等时返回 None."""
    low = pace.interval_s
    high = pace.interval_max_s if pace.interval is SeriesImageInterval.RANDOM else low
    if high <= 0:
        return None

    async def wait() -> None:
        await sleep(random.uniform(low, high) if high > low else low)

    return wait


class SeriesRefreshHandler(TaskHandler[SeriesRefreshPayload, SeriesRefreshResult]):
    def __init__(
        self,
        repo: Repository,
        factory: CrawlerFactory,
        images: SeriesCatalogImageCache | None = None,
        classifier: SeriesKindClassifier | None = None,
        *,
        pacing: Callable[[], SeriesCatalogConfig] = SeriesCatalogConfig,
    ) -> None:
        super().__init__(SeriesRefreshPayload, SeriesRefreshResult)
        self._repo = repo
        self._factory = factory
        self._images = images
        self._classifier = classifier or SeriesKindClassifier(repo)
        self._pacing = pacing

    async def handle(self, payload: SeriesRefreshPayload) -> TaskResult[SeriesRefreshResult]:
        source = await self._factory.get_series_source()
        run = _Run(pacing=self._pacing())
        if payload.reclassify:
            return await self._reclassify(payload, source, run)
        if payload.prune_links:
            run.pruned = await self._repo.prune_series_catalog_links(dry_run=payload.dry_run)
            return TaskResult(success=True, result=self._result(run))
        pending: list[SeriesRef] = []
        catalog_ids: list[int] = []
        reopened: list[str] = []  # (fork) 撤掉了联动作品结论、这次要重判的系列名
        refresh_all = (
            payload.series_id is None
            and payload.catalog_id is None
            and not payload.subscribed_only
            and not payload.catalog_ids
        )

        if payload.catalog_id is not None:
            if await self._repo.get_series_catalog(payload.catalog_id) is None:
                return TaskResult(
                    success=False, error=f"清单 {payload.catalog_id} 不存在", error_kind=TaskErrorKind.TARGET_MISSING
                )
            catalog_ids = [payload.catalog_id]
        elif payload.series_id is not None:
            ref = await self._repo.get_series_ref(payload.series_id)
            if ref is None:
                return TaskResult(
                    success=False, error=f"系列 {payload.series_id} 不存在", error_kind=TaskErrorKind.TARGET_MISSING
                )
            existing = await self._repo.get_series_catalog_id(ref.id)
            if existing is None:
                pending = [ref]
            else:
                catalog_ids = [existing]
        elif payload.catalog_ids:  # (fork)
            catalog_ids = list(payload.catalog_ids)
        elif payload.subscribed_only:
            catalog_ids = await self._repo.list_series_catalog_ids(subscribed_only=True)
        else:
            # 先清掉无效关联 (没有影片的系列、联动作品错挂等), 它们会回到「没有清单」里按新规则重新解析.
            run.pruned = await self._repo.prune_series_catalog_links()
            if reopened := await self._repo.reopen_foreign_series_links():  # (fork)
                logger.info("foreign series verdicts reopened", count=len(reopened), series=reopened[:20])
            pending = await self._repo.list_series_without_catalog()
            catalog_ids = await self._repo.list_series_catalog_ids(in_use_only=True)

        # (fork) 已有关联与影片的 DMM 系列 ID 不符的改关联, 改到的清单一并刷新
        moved = await recheck_links(self._repo, None if refresh_all else catalog_ids, series_id=payload.series_id)
        run.resolved += len(moved)
        # 指定系列时只管它现在的清单 (原清单不再属于它, 不刷新也不订阅)
        catalog_ids = moved if payload.series_id and moved else list(dict.fromkeys([*catalog_ids, *moved]))

        total = len(pending) + len(catalog_ids)
        done = 0
        resolved_ids: list[int] = []
        for ref in pending:
            if run.aborted:
                break
            await self.report_progress(done, total, ref.name)
            done += 1
            resolved = await self._resolve(source, ref, run)
            if ref.name in reopened:  # (fork, Q239) 重判的结果: 清单 id, 空是仍没关联
                logger.info("foreign series verdict rechecked", series=ref.name, catalog=resolved)
            if resolved is not None:
                resolved_ids.append(resolved)
        # 全部刷新: 刚建的清单也在内, 以解析之后的清单表为准; 单个系列只刷新它自己的.
        catalog_ids = (
            await self._repo.list_series_catalog_ids(in_use_only=True) if refresh_all else [*catalog_ids, *resolved_ids]
        )
        if payload.subscribe:
            await self._repo.set_series_catalogs_subscribed(catalog_ids, True)
        for catalog_id in catalog_ids:
            if run.aborted:
                break
            await self.report_progress(done, total, str(catalog_id))
            done += 1
            failed_before = run.failed
            await self._refresh(source, catalog_id, run)
            if run.failed > failed_before:  # (fork)
                run.failed_catalogs.append(catalog_id)

        result = self._result(run)
        again = None
        if ids := run.failed_catalogs:  # (fork) 只重刷没刷新成的清单
            update = {
                "series_id": None,
                "catalog_id": None,
                "catalog_ids": ids,
                "subscribed_only": False,
                "subscribe": False,
            }
            reason = "来源请求没成功"
            again = RetryPlan(
                reason,
                payload.model_copy(update=update).model_dump(mode="json"),
                len(ids),
                network=run.consecutive_failures > 0 or any("连不上" in w for w in run.warnings),
            )
        if run.aborted:
            return TaskResult(success=False, result=result, error="DMM 连续请求失败, 已中止; 剩余系列留待下次刷新")
        return TaskResult(success=True, result=result, retry=again)

    @staticmethod
    def _result(run: _Run) -> SeriesRefreshResult:
        report = run.classified
        return SeriesRefreshResult(
            resolved=run.resolved,
            unresolved=run.unresolved,
            refreshed=run.refreshed,
            failed=run.failed,
            new_works=run.new_works + run.mgstage.new_works,
            mgstage_merged=run.mgstage.merged,
            mgstage_failed=run.mgstage.failed,
            images_cached=run.images_cached,
            images_not_found=run.images_not_found,
            kind_counts=dict(report.kinds),
            kind_changed=report.changed,
            kind_rule=report.rule,
            kind_asked=report.asked,
            kind_adopted=report.adopted,
            kind_unsure=report.unavailable + report.low_confidence + report.undecided,
            warnings=list(dict.fromkeys([*run.warnings, *report.warnings]))
            + ([f"{run.image_errors} 部作品下图出错"] if run.image_errors else []),
            links_removed=dict(run.pruned.removed),
            link_samples=list(run.pruned.samples),
        )

    async def _reclassify(
        self, payload: SeriesRefreshPayload, source: SeriesCatalogSource, run: _Run
    ) -> TaskResult[SeriesRefreshResult]:
        """只重判作品种类, 不联网刷新清单 (``dry_run`` 只算不写)."""
        if payload.catalog_id is not None:
            if await self._repo.get_series_catalog(payload.catalog_id) is None:
                return TaskResult(
                    success=False, error=f"清单 {payload.catalog_id} 不存在", error_kind=TaskErrorKind.TARGET_MISSING
                )
            catalog_ids = [payload.catalog_id]
        else:
            catalog_ids = await self._repo.list_series_catalog_ids()
        run.classified = await self._classifier.classify(
            catalog_ids, source, dry_run=payload.dry_run, use_llm=payload.use_llm
        )
        return TaskResult(success=True, result=self._result(run))

    async def _classify(self, source: SeriesCatalogSource, catalog_id: int, run: _Run) -> None:
        """刷新后给这个清单的作品分类; 失败只记日志, 不影响刷新结果 (下次刷新再判)."""
        try:
            report = await self._classifier.classify([catalog_id], source)
        except Exception as exc:
            task_issues.warn("系列作品分类", f"清单 {catalog_id}", exc)
            logger.warning("series kind classify failed", catalog_id=catalog_id, exc_info=True)
            run.warnings.append(f"清单 {catalog_id}: 作品种类没分成, 稍后再试")  # (fork)
            return
        run.classified.add(report)

    async def _resolve(self, source: SeriesCatalogSource, ref: SeriesRef, run: _Run) -> int | None:
        """确定本地系列的 DMM 系列 ID 并关联清单, 返回清单 id; 无法确定则记下原因, 返回 None."""
        lookup_failed: SeriesLookupError | None = None  # (fork)
        try:
            found = await self._find_series(source, ref)
        except SourceError as e:
            run.consecutive_failures += 1
            run.unresolved += 1
            await self._repo.mark_series_unresolved(ref.id, f"DMM 请求失败: {describe_source_error(e)}")
            logger.warning("series id lookup failed", series=ref.name, error=str(e))
            return None
        except SeriesLookupError as e:  # (fork) 查失败不当成「解析不出」; 下面按本地影片反查仍可试
            found, lookup_failed = None, e
        else:
            run.consecutive_failures = 0
        if found is None:
            # 按名字解析不出时用本地影片反查: 影片的番号大多出现在某个清单的作品里 (门槛见 ``catalog_by_films``).
            by_films = await self._repo.find_catalog_by_films(ref.name)
            if by_films is not None:
                found = SourceSeries(id=by_films.dmm_series_id, name=by_films.name)
                logger.info(
                    "series linked by films", series=ref.name, catalog=by_films.catalog_id, matched=by_films.matched
                )
        if found is None and lookup_failed is not None:  # (fork)
            run.unresolved += 1
            run.warnings.append(f"系列 {ref.name}: {lookup_failed}")
            await self._repo.mark_series_unresolved(ref.id, str(lookup_failed))
            return None
        if found is None:
            run.unresolved += 1
            films = await self._repo.list_series_films(ref.name, _PROBE_FILMS)
            await self._repo.mark_series_unresolved(ref.id, unresolved_reason(ref.name, films))  # (fork)
            return None
        conflict = await self._repo.series_link_conflict(ref.name, found.id, found.name)
        if conflict is not None:
            run.unresolved += 1
            await self._repo.mark_series_unresolved(ref.id, conflict)
            logger.info("series link rejected", series=ref.name, dmm_series_id=found.id, reason=conflict)
            return None
        catalog = await self._repo.link_series_catalog(ref.id, found.id, found.name or ref.name)
        run.resolved += 1
        return catalog.id

    async def _find_series(self, source: SeriesCatalogSource, ref: SeriesRef) -> SourceSeries | None:
        """先看影片来源快照里记的系列 ID, 再查 r18 镜像 (不联网), 然后联网问 DMM (配信柜台, 再通販柜台), 最后按名字在镜像里认."""
        films = await self._repo.list_series_films(ref.name, _PROBE_FILMS)
        for film in films:
            series_id = _raw_series_id(film)
            if series_id is not None:
                return SourceSeries(id=series_id, name=ref.name)
        mirror_failed: SeriesLookupError | None = None  # (fork) 镜像读不出时照常问 DMM, 都没认出来才报
        for film in films:
            try:
                found = await source.r18_series(film.number)
            except SeriesLookupError as e:
                mirror_failed = e
                break
            if found is not None:
                return found
        lookups = 0
        for film in films:
            content_id = _dmm_content_id(film)
            if content_id is None:
                continue
            found = await source.dmm_series(content_id)
            if found is not None:
                return found
            lookups += 1
            if lookups >= _DMM_LOOKUPS:
                break
        # (fork) 配信柜台没把作品挂进系列, 系列名来自通販页: 系列 ID 也从通販商品页取.
        mono_cids = [cid for film in films for cid in _dmm_mono_cids(film)]
        for mono_cid in list(dict.fromkeys(mono_cids))[:_DMM_MONO_LOOKUPS]:
            found = await source.dmm_mono_series(mono_cid)
            if found is not None:
                return found
        # (fork) 影片自己没挂系列, 但 DMM 有这家片商的同名系列 (多是打码写法): 按名字认, 对上几个的不取.
        for film in films:
            found = named_like(ref.name, await source.r18_maker_series(film.number))
            if found is not None:
                return found
        if mirror_failed is not None:  # (fork)
            raise mirror_failed
        return None

    async def _refresh(self, source: SeriesCatalogSource, catalog_id: int, run: _Run) -> None:
        catalog = await self._repo.get_series_catalog(catalog_id)
        if catalog is None:
            return
        lookup_failed: SeriesLookupError | None = None
        try:
            works = await source.list_works(catalog.dmm_series_id)
        except SeriesLookupError as e:  # (fork)
            works, lookup_failed = e.works, e
        except SourceError as e:
            run.consecutive_failures += 1
            run.failed += 1
            await self._repo.record_series_refresh_error(catalog_id, f"DMM 请求失败: {describe_source_error(e)}")
            logger.warning("series works fetch failed", catalog_id=catalog_id, error=str(e))
            return
        run.consecutive_failures = 0
        if not works:
            # 空结果多半是接口临时异常; 照单合并会把已有作品全标成「来源已无」.
            run.failed += 1
            reason = str(lookup_failed) if lookup_failed else "DMM 没有返回这个系列的任何作品"
            await self._repo.record_series_refresh_error(catalog_id, reason)
            return
        extra, backfill, missed = await self._merged_works(source, catalog_id)  # (fork, Q534)
        works = [*works, *extra]  # 同号以清单自己系列的为准
        lookup_failed = lookup_failed or missed
        run.new_works += await self._repo.apply_series_works(
            catalog_id, works, partial=lookup_failed is not None, backfill=backfill
        )
        if lookup_failed is not None:  # (fork)
            run.warnings.append(f"清单 {catalog.name}: {lookup_failed}")
            await self._repo.record_series_refresh_error(catalog_id, str(lookup_failed))
        run.refreshed += 1
        # (fork) 同一系列在 MGStage 的一览并进来 (只在 MGStage 有的作品也要分类、下图)
        mgstage_only = await sync_mgstage(self._repo, source, catalog, {w.number.upper() for w in works}, run.mgstage)
        refreshed = await self._repo.get_series_catalog(catalog_id)  # (fork) 一览突然少了很多时清单上记着提醒
        if lookup_failed is None and refreshed is not None and refreshed.refresh_error:
            run.warnings.append(f"清单 {catalog.name}: {refreshed.refresh_error}")
        await self._classify(source, catalog_id, run)
        works = await self._with_dvd_covers(catalog_id, works)
        await self._cache_images([(SiteName.DMM, works), (SiteName.MGSTAGE, mgstage_only)], run)

    async def _merged_works(
        self, source: SeriesCatalogSource, catalog_id: int
    ) -> tuple[list[SeriesWork], set[str], SeriesLookupError | None]:
        """(fork, Q534) 并进本地系列的另一些 DMM 系列的作品: (作品, 其中第一次带进来的番号, 没查成的原因)."""
        works: list[SeriesWork] = []
        backfill: set[str] = set()
        failed: SeriesLookupError | None = None
        ids = await self._repo.list_merged_series_ids(catalog_id)
        if not ids:
            return works, backfill, failed
        known = {row.number.upper() for row in await self._repo.list_series_catalog_works(catalog_id)}
        for series_id in ids:
            try:
                more = await source.list_works(series_id)
            except SeriesLookupError as e:
                more, failed = e.works, e
            except SourceError as e:
                if e.reason is not FailureReason.NOT_FOUND:  # 系列页已删除: 没有可取的, 不算没查成
                    failed = SeriesLookupError(f"并进来的系列 {series_id} 查询")
                    logger.warning("merged series works fetch failed", series_id=series_id, error=str(e))
                continue
            numbers = {work.number.upper() for work in more}
            if not numbers & known:
                backfill |= numbers
            works.extend(more)
        return works, backfill, failed

    async def _with_dvd_covers(self, catalog_id: int, works: Sequence[SeriesWork]) -> list[SeriesWork]:
        """(fork) 带上同一部片的 DVD 封套候选, 给只有竖版封面的作品用; 原片番号取刚判好的种类."""
        if self._images is None:
            return list(works)
        origins = {row.number.upper(): row.kind_of for row in await self._repo.list_series_catalog_works(catalog_id)}
        covers = dvd_cover_candidates(works, origins)
        return [work.model_copy(update={"dvd_covers": covers.get(work.number, [])}) for work in works]

    async def _cache_images(self, groups: Sequence[tuple[SiteName, Sequence[SeriesWork]]], run: _Run) -> None:
        """清单里还没缓存 (或到了重试时间) 的作品下图; 下图失败不影响清单刷新的结果.

        (fork) 按作品来自哪个网站的一览分组, 一组下完再下下一组; 组内按该站的节奏 (``SeriesCatalogConfig.image_download``)
        一部一部下或几部同时下, 每张图前按设置等待.
        片库里已有同号影片且拿到封面的作品不下 (页面用片库那部影片的封面); 片库没封面的照常下. 连续停止只数第一次尝试就失败的作品: 重试中的作品再失败
        不计入也不清零, 免得一批永久失败的旧作品把后面新作品的下图误停. 几部同时下时「连续」按完成先后数.
        """
        if self._images is None:
            return
        images = self._images
        library = await self._repo.library_covers_by_number([w.number for _, works in groups for w in works])
        for site, works in groups:
            # 同号只下一次: 几部同时下时两份同号作品会同时写一个目录.
            todo: dict[str, SeriesWork] = {}
            for work in works:
                owned = library.get(work.number.upper())
                if (owned is None or owned.cover_url is None) and work.number not in todo:
                    todo[work.number] = work
            if not todo:
                continue
            pace = run.pacing.pace(site)
            pause = image_pause(pace)
            queue = iter(todo.values())
            workers = min(pace.workers if pace.parallel else 1, len(todo))
            await asyncio.gather(*(self._image_worker(images, queue, run, pause) for _ in range(workers)))
            if run.images_stopped:
                logger.warning("series work images stopped after consecutive failures", site=str(site))
                return

    @staticmethod
    async def _image_worker(
        images: SeriesCatalogImageCache,
        queue: Iterator[SeriesWork],
        run: _Run,
        pause: Callable[[], Awaitable[None]] | None,
    ) -> None:
        """从共用的队列里一部接一部取作品下图, 直到取完或连续失败停下."""
        for work in queue:
            if run.images_stopped:
                return
            try:
                cached = await images.fill(work, pause=pause)
            except Exception as exc:
                task_issues.warn("缓存系列作品图", work.number, exc)
                logger.warning("series work image cache failed", number=work.number, exc_info=True)
                run.image_errors += 1  # (fork)
                continue
            if cached is None:
                continue
            retrying = getattr(cached, "failures", 1) > 1
            if cached.status == "failed" or (getattr(cached, "stills_incomplete", False) and retrying):
                # 重试中的作品再失败 (封面或补剧照): 不计入连续失败, 不清零, 也不算本次缓存成功.
                if cached.status == "failed" and not retrying:
                    run.image_failures += 1
                continue
            run.image_failures = 0
            if cached.status == "cached":
                run.images_cached += 1
            else:
                run.images_not_found += 1
