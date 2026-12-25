"""合集识别 (fork): 仓库的结果 -> 接口模型."""

from collections.abc import Mapping, Sequence

from ...compilation.models import CompilationFilm, Link, is_tentative
from ...db.models import Metadata
from ...db.repos.compilations import CompilationView
from ...db.repository import Repository
from ..models.compilation_detail import CompilationLinkItem, MovieCompilationDetail, SoundSpan
from ..models.compilations import CompilationBadge
from ..models.metadata import MetadataListItem

__all__ = ["compilation_badges", "compilation_detail", "linked_ids"]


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
