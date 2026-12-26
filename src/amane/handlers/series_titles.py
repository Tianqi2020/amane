"""(fork) 给系列清单里没有日文标题的作品补标题 (r18.dev 没有日文标题时清单里是它的英文标题, 内容也不一定对得上).

次序: 片库里同番号影片的标题 (发售日有冲突的是别的片, 不用); avbase 缓存 (``compilations.db``) 里同一部作品的标题; javbus; 都没有才留着英文. 缓存里没有的番号由
``COMPILATION_SYNC`` 到 avbase 补问 (``compilation/lookup.py::plan_title_lookups``), avbase 问过还缺的问 javbus (``plan_javbus_lookups``). 番号可能撞到别的片, 核对是同一部才用,
演员空着的顺带补上. javbus 的名单有标题作证而已有名单与它一个人都不重合时换掉已有的. 改了标题的清单重新判种类; 画面形态与各类计数读取时按标题现算.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

import structlog

from ..aggregate.identity import Dimension, PairComparison, build_views, compare_views
from ..compilation.lookup import JAVBUS_MARK, JAVBUS_RETRY_MARK
from ..compilation.numbers import number_key
from ..crawlers.base import BrokenDetailError
from ..crawlers.models import MediaMetadata, SearchQuery, SeriesWork, film_actors
from ..crawlers.series_numbers import has_japanese, named_in_title, shares_cast
from ..crawlers.sites.javbus import strict_miss
from ..db.repos.series_catalogs import SeriesTitleFill
from ..enums import SiteName
from ..net.errors import FailureReason, SourceError
from ..parsing.actor_name import split_actor_aliases
from ..utils.text import strip_number_prefix
from .series_cover_rescue import same_film

if TYPE_CHECKING:
    from ..compilation.avbase import AvbaseWork
    from ..compilation.store import CompilationStore
    from ..crawlers.base import Crawler
    from ..db.repos.series_catalogs import LibraryTitle, SeriesTitleGap
    from ..db.repository import Repository
    from .series_classify import SeriesKindClassifier

__all__ = ["JavbusReport", "fetch_javbus_titles", "fill_series_titles", "title_fills"]

logger = structlog.get_logger()

_REQUESTS_PER_NUMBER = 2
"""javbus 一个番号按直达页加详情页算两个请求 (要回退检索时会多一两个)."""
_MAX_SERVER_FAILURES = 3
"""连续这么多个番号服务器错误或超时就停."""


def _compare(work: SeriesWork, data: MediaMetadata) -> PairComparison:
    listed = MediaMetadata(number=work.number, title=work.title, release=work.release, actors=film_actors(work.actors))
    ours, theirs = build_views([("series", listed), (SiteName.AVBASE, data)])
    return compare_views(ours, theirs)


def _is_same(work: SeriesWork, title: str | None, release: str | None, actors: Sequence[str]) -> bool:
    """番号之外还要有依据: 过得了封面兜底的身份核对; 有一边没写演员、比不出两项时, 发售日一致且没有冲突."""
    data = MediaMetadata(number=work.number, title=title, release=release, actors=film_actors(actors))
    if same_film(work, SiteName.AVBASE, data):
        return True
    if work.actors and actors:
        return False
    pair = _compare(work, data)
    return Dimension.DATE in pair.agree and not pair.conflict


def _library_title(work: SeriesWork, films: Sequence[LibraryTitle]) -> str | None:
    """同号只有一部时发售日没有冲突就用它 (演员写法不同、有一边缺发售日都照用); 有几部 (同号不同片) 时只用核对得上的那部."""
    if len(films) > 1:
        films = [f for f in films if _is_same(work, f.title, f.release, f.actors)]
    else:
        films = [
            f
            for f in films
            if Dimension.DATE not in _compare(work, MediaMetadata(number=work.number, release=f.release)).conflict
        ]
    return next((f.title for f in films if f.title and has_japanese(f.title)), None)


def title_fills(gaps: Sequence[SeriesTitleGap], works: Sequence[AvbaseWork]) -> list[SeriesTitleFill]:
    cached: dict[str, list[AvbaseWork]] = {}
    for found in works:
        cached.setdefault(found.key, []).append(found)
    fills: list[SeriesTitleFill] = []
    for gap in gaps:
        row = gap.work
        if row.id is None:
            continue
        work = SeriesWork(
            number=row.number,
            content_id=row.content_id,
            title=row.title,
            release=row.release,
            actors=list(row.actors or ()),
        )
        same = [f for f in cached.get(number_key(row.number), []) if _is_same(work, f.title, f.release, f.actors)]
        # 核对得上的不止一条且说法不同时分不出是哪一部, 不用
        titles = {f.title for f in same if has_japanese(f.title)}
        casts = {f.actors for f in same if f.actors}
        title = _library_title(work, gap.library) or (titles.pop() if len(titles) == 1 else None)
        actors = list(casts.pop()) if not work.actors and len(casts) == 1 else []
        if title or actors:
            fills.append(SeriesTitleFill(row.id, title, actors))
    return fills


async def fill_series_titles(
    repo: Repository, works: Sequence[AvbaseWork], classifier: SeriesKindClassifier, held: Collection[str] = ()
) -> list[str]:
    """按手头的资料补一遍, 返回仍没有日文标题的番号 (暂停处理的不动也不返回)."""
    gaps = [g for g in await repo.list_series_title_gaps() if g.work.number not in held]
    fills = title_fills(gaps, works)
    await _apply(repo, fills, classifier)
    titled = {fill.work_id for fill in fills if fill.title}
    return list(dict.fromkeys(g.work.number for g in gaps if g.work.id not in titled))


async def _apply(repo: Repository, fills: Sequence[SeriesTitleFill], classifier: SeriesKindClassifier) -> None:
    changed, catalogs = await repo.fill_series_titles(fills)
    if changed:
        logger.info("series work titles filled", works=changed, catalogs=len(catalogs))
        try:
            # 只按规则判, 不问大模型: 问不到时会把清单里没改动的作品也写成「正片、待大模型判定」. 规则判不出的维持原判
            report = await classifier.classify(catalogs, None, use_llm=False)
            if unjudged := report.works - sum(report.kinds.values()):
                logger.info("series works left for the llm after title fill", works=unjudged)
        except Exception:
            # 种类维持原判, 这些作品规则版本已归零, 下次刷新清单时重判
            logger.warning("series kind classify after title fill failed", exc_info=True)


def _javbus_fill(gap: SeriesTitleGap, data: MediaMetadata) -> SeriesTitleFill | None:
    """javbus 的这一页是清单里的这部: 番号一致, 发售日与片长不冲突. 两边都有发售日时要一致; 发售日比不了时要演员或片长对得上."""
    row = gap.work
    if row.id is None or number_key(data.number) != number_key(row.number):
        return None
    listed = MediaMetadata(
        number=row.number, release=row.release, runtime=row.runtime_mins, actors=film_actors(row.actors or ())
    )
    ours, theirs = build_views([("series", listed), (SiteName.JAVBUS, data)])
    pair = compare_views(ours, theirs)
    if Dimension.DATE in pair.conflict or Dimension.RUNTIME in pair.conflict:
        return None
    if Dimension.DATE not in pair.agree:
        if row.release and data.release:  # 差两个月以上、不到半年: 不算一致
            return None
        if Dimension.ACTORS in pair.conflict or not {Dimension.ACTORS, Dimension.RUNTIME} & set(pair.agree):
            return None
    title = strip_number_prefix(data.title, data.number)
    title = title if title and has_japanese(title) else None
    names = list(dict.fromkeys(split_actor_aliases(actor.name)[0] for actor in data.actors))
    replace = bool(row.actors) and named_in_title(title, names) and not shares_cast(row.actors or (), names)
    actors = names if replace or not row.actors else []
    return SeriesTitleFill(row.id, title, actors, replace) if title or actors else None


@dataclass(slots=True)
class JavbusReport:
    requests: int = 0
    pending: int = 0
    """还没问的番号数."""
    stopped: str | None = None


async def fetch_javbus_titles(
    repo: Repository,
    crawler: Crawler,
    store: CompilationStore,
    numbers: Sequence[str],
    classifier: SeriesKindClassifier,
    *,
    limit: int,
    on_request: Callable[[int], Awaitable[None]] | None = None,
) -> JavbusReport:
    """逐个番号问 javbus, 查到即写进清单. 站点明确没有或核对不上的记下, 隔一阵再问; 补到标题的不记 (以后别的清单里还能问).

    残缺页、单个番号服务器错误或超时记短间隔; 限速、拦截、验证页、连不上、连续服务器错误时停下, 不记.
    同号有几部片时只看爬虫给的第一条 (不传文件时长), 核对不上就算没补成."""
    gaps: dict[str, list[SeriesTitleGap]] = {}
    for gap in await repo.list_series_title_gaps():
        gaps.setdefault(number_key(gap.work.number), []).append(gap)
    report = JavbusReport(pending=len(numbers))
    failures = 0
    for done, number in enumerate(numbers, 1):
        if report.requests + _REQUESTS_PER_NUMBER > limit:
            break
        report.requests += _REQUESTS_PER_NUMBER
        data, mark = None, JAVBUS_MARK
        try:
            with strict_miss():
                data = await crawler.fetch(SearchQuery(number=number))
            failures = 0
        except BrokenDetailError:
            mark = JAVBUS_RETRY_MARK
        except SourceError as exc:
            if exc.reason in (FailureReason.SERVER_ERROR, FailureReason.TIMEOUT):
                failures += 1
                mark = JAVBUS_RETRY_MARK
            if exc.reason is not FailureReason.NOT_FOUND and (
                mark != JAVBUS_RETRY_MARK or failures >= _MAX_SERVER_FAILURES
            ):
                report.stopped = f"javbus {exc.reason}: {number}"
                break
        titled = False
        if data is not None:
            found = [_javbus_fill(gap, data) for gap in gaps.get(number_key(number), ())]
            await _apply(repo, [fill for fill in found if fill is not None], classifier)
            titled = bool(found) and all(fill is not None and fill.title for fill in found)
        if not titled:
            await store.mark_looked_up([f"{mark}{number}"])
        report.pending -= 1
        if on_request is not None:
            await on_request(done)
    return report
