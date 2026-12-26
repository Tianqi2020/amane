"""(fork) 给系列清单里没有日文标题的作品补标题 (r18.dev 没有日文标题时清单里是它的英文标题, 内容也不一定对得上).

次序: 片库里同番号影片的标题 (发售日有冲突的是别的片, 不用); avbase 缓存 (``compilations.db``) 里同一部作品的标题; 都没有才留着英文. 缓存里没有的番号由
``COMPILATION_SYNC`` 到 avbase 补问 (``compilation/lookup.py::plan_title_lookups``). avbase 的番号可能撞到别的片, 核对是同一部才用,
演员空着的顺带补上. 改了标题的清单重新判种类; 画面形态与各类计数读取时按标题现算.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import TYPE_CHECKING

import structlog

from ..aggregate.identity import Dimension, PairComparison, build_views, compare_views
from ..compilation.numbers import number_key
from ..crawlers.models import MediaMetadata, SeriesWork, film_actors
from ..crawlers.series_numbers import has_japanese
from ..db.repos.series_catalogs import SeriesTitleFill
from ..enums import SiteName
from .series_cover_rescue import same_film

if TYPE_CHECKING:
    from ..compilation.avbase import AvbaseWork
    from ..db.repos.series_catalogs import LibraryTitle, SeriesTitleGap
    from ..db.repository import Repository
    from .series_classify import SeriesKindClassifier

__all__ = ["fill_series_titles", "title_fills"]

logger = structlog.get_logger()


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
    titled = {fill.work_id for fill in fills if fill.title}
    return list(dict.fromkeys(g.work.number for g in gaps if g.work.id not in titled))
