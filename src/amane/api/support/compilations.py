"""合集识别 (fork): 仓库的结果 -> 接口模型."""

from collections.abc import Collection, Mapping, Sequence

from ...compilation.kinds import LinkBasis
from ...compilation.models import CompilationFilm, Link, Overlap, is_tentative
from ...compilation.overlap import coverage_of
from ...db.models import Metadata
from ...db.repos.compilations import CompilationView, FilmOverlaps
from ...db.repository import Repository
from ..models.compilation_detail import (
    CompilationCoverage,
    CompilationLinkItem,
    ContentOverlapBrief,
    ContentOverlapItem,
    MovieCompilationDetail,
    SoundSpan,
)
from ..models.compilations import CompilationBadge
from ..models.metadata import MetadataListItem

__all__ = [
    "compilation_badges",
    "compilation_coverage",
    "compilation_detail",
    "linked_ids",
    "overlap_briefs",
    "overlap_items",
]


def _badge(film: CompilationFilm) -> CompilationBadge:
    return CompilationBadge(
        kind=film.kind, total=film.total, in_library=film.in_library, level=film.level, presence=film.presence
    )


async def compilation_badges(repo: Repository, items: Sequence[Metadata]) -> dict[int, CompilationBadge]:
    films = await repo.movie_compilations([item.id for item in items if item.id is not None])
    return {metadata_id: _badge(film) for metadata_id, film in films.items()}


def linked_ids(view: CompilationView) -> list[int]:
    """详情里要显示的库内影片."""
    ids = [link.source_id for link in view.sources] + [link.compilation_id for link in view.containers]
    return list(dict.fromkeys(i for i in ids if i is not None))


def overlap_items(
    overlaps: FilmOverlaps, movies: Mapping[int, MetadataListItem]
) -> tuple[list[ContentOverlapItem], list[ContentOverlapItem]]:
    """(本片被标的, 本片包含别人的). 对方: 前者是 ``other_id``, 后者是被标的 ``metadata_id``."""

    def item(row: Overlap, other_id: int) -> ContentOverlapItem:
        return ContentOverlapItem(
            number=row.other_number,
            presence=row.presence,
            relation=row.relation,
            basis=row.basis,
            unmatched_seconds=row.unmatched_seconds,
            longest_gap_seconds=row.longest_gap_seconds,
            covered_ratio=row.covered_ratio,
            movie=movies.get(other_id),
        )

    return (
        [item(row, row.other_id) for row in overlaps.marked],
        [item(row, row.metadata_id) for row in overlaps.covering],
    )


def compilation_coverage(
    view: CompilationView, film_seconds: float | None, discarded: Collection[int] = ()
) -> CompilationCoverage | None:
    """本片不是合集, 或没有声纹对上的段时为空. 用户去掉的关系不算; ``discarded`` 里的原片不算在库, 它们的段也不算."""
    if view.film is None:
        return None
    heard = [link for link in view.sources if not link.removed and LinkBasis.SOUND in link.bases and link.spans]
    if not heard:
        return None
    gone = sum(1 for link in view.sources if not is_tentative(link) and link.source_id in discarded)
    spans = [span for link in heard if link.source_id not in discarded for span in link.spans]
    coverage = coverage_of(film_seconds, spans)
    return CompilationCoverage(
        sources_total=view.film.total,
        sources_in_library=view.film.in_library - gone,
        film_seconds=coverage.film_seconds,
        matched_ratio=coverage.ratio,
        unmatched_seconds=coverage.unmatched_seconds,
    )


def overlap_briefs(overlaps: FilmOverlaps) -> tuple[list[ContentOverlapBrief], list[ContentOverlapBrief]]:
    """同 ``overlap_items``, 只带番号与影片 id."""

    def brief(row: Overlap, movie_id: int) -> ContentOverlapBrief:
        return ContentOverlapBrief(
            movie_id=movie_id,
            number=row.other_number,
            presence=row.presence,
            relation=row.relation,
            basis=row.basis,
        )

    return (
        [brief(row, row.other_id) for row in overlaps.marked],
        [brief(row, row.metadata_id) for row in overlaps.covering],
    )


def compilation_detail(view: CompilationView, movies: Mapping[int, MetadataListItem]) -> MovieCompilationDetail:
    def source(link: Link) -> CompilationLinkItem:
        movie = movies.get(link.source_id) if link.source_id is not None else None
        return _item(link, key=link.source_key, number=link.source_number, movie=movie)

    def container(link: Link) -> CompilationLinkItem:
        movie = movies.get(link.compilation_id) if link.compilation_id is not None else None
        item = _item(link, key=link.compilation_key, number=link.compilation_number, movie=movie)
        return item.model_copy(update={"kind": link.compilation_kind})

    return MovieCompilationDetail(
        badge=_badge(view.film) if view.film is not None else None,
        sources=[source(link) for link in view.sources if not is_tentative(link)],
        candidates=[source(link) for link in view.sources if is_tentative(link) and not link.removed],
        removed=[source(link) for link in view.sources if link.removed],
        containers=[container(link) for link in view.containers],
    )


def _item(link: Link, *, key: str, number: str, movie: MetadataListItem | None) -> CompilationLinkItem:
    return CompilationLinkItem(
        key=key,
        number=number,
        title=link.title,
        level=link.level,
        bases=sorted(link.bases),
        unheard=link.unheard,
        spans=[SoundSpan(start=start, end=end, source_start=at) for start, end, at in link.spans],
        movie=movie,
    )
