"""重算合集: 读片库与 avbase 关系, 判定后整批替换主库的结果, 并让影片标签跟上."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from ..aggregate.special_edition import COMPILATION_TAG, is_compilation
from ..aggregate.stale import current_sources
from ..db.repo_types import MetadataFacetChange
from ..enums import SiteName, TaskType
from .judge import judge
from .kinds import COMPILATION_TAGS, TAG_LEVELS
from .models import CompilationFilm, Judgment, LibraryFilm, SoundResult

if TYPE_CHECKING:
    from ..aggregate.models import AggregatedMetadata
    from ..db.models import Metadata
    from ..db.repos.compilations import CompilationFilmRow
    from ..db.repository import Repository
    from .avbase import AvbaseWork

__all__ = [
    "FilmTags",
    "Library",
    "RecomputeStats",
    "apply_compilation_tag",
    "compilation_tag",
    "edit_link",
    "load_library",
    "recompute",
]

OWN_TAGS = frozenset(COMPILATION_TAGS.values()) - {COMPILATION_TAG}
"""只由合集识别写入的标签, 不该带时直接去掉; 「合集」还有别的来历 (``special_edition``), 只去掉自己加过的."""


@dataclass(frozen=True, slots=True)
class FilmTags:
    tags: tuple[str, ...]
    locked: bool


@dataclass(slots=True)
class Library:
    films: list[LibraryFilm] = field(default_factory=list)
    tags: dict[int, FilmTags] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RecomputeStats:
    judged: int
    kinds: dict[str, int]
    links: int
    tags_changed: int


def compilation_tag(film: CompilationFilm) -> str | None:
    """这部合集该带的标签; 只有推断或没找到名单的不带."""
    return COMPILATION_TAGS[film.kind] if film.level in TAG_LEVELS else None


async def apply_compilation_tag(repo: Repository, metadata: AggregatedMetadata, prior: Metadata | None) -> None:
    """刮削结果补上已判定的合集标签 (来源站没有这个分类, 不补会被刮削去掉). 只读库."""
    if prior is None or prior.id is None:
        return
    film = (await repo.movie_compilations([prior.id])).get(prior.id)
    tag = compilation_tag(film) if film is not None else None
    if tag is not None and tag not in metadata.tags:
        metadata.tags = [*metadata.tags, tag]


async def load_library(repo: Repository, metadata_ids: Sequence[int] | None = None) -> Library:
    """``metadata_ids`` 为空读全部影片."""
    library = Library()
    async for page in repo.compilation_film_pages(metadata_ids):
        library.films += await asyncio.to_thread(_convert, page)
        library.tags.update({row.id: FilmTags(row.tags, row.tags_locked) for row in page})
    return library


async def recompute(
    repo: Repository,
    library: Library,
    works: Sequence[AvbaseWork],
    sounds: Sequence[SoundResult] = (),
    unchecked: Collection[str] | None = None,
) -> RecomputeStats:
    """判定期间用户又改了收录关系就按新的再算一遍, 不让整批替换盖掉刚做的修改."""
    changed: set[int] = set()
    while True:
        edits = await repo.compilation_edits()
        judgment = await asyncio.to_thread(judge, library.films, works, edits, sounds, unchecked)
        before = {film.metadata_id: film for film in await repo.all_movie_compilations()}
        judgment = await _keep_held(repo, judgment, before)
        after = {film.metadata_id: film for film in judgment.films}
        # 标签先于结果写入: 中断后重跑仍能由旧结果知道「合集」是不是之前加的
        applied = await _write_tags(repo, library, before, after)
        await repo.replace_compilations(judgment)
        for change in applied:
            changed.add(change.metadata_id)
            library.tags[change.metadata_id] = FilmTags(tuple(change.before), locked=False)
        if await repo.compilation_edits() == edits:
            break
    return RecomputeStats(
        judged=len(library.films),
        kinds=dict(Counter(film.kind.value for film in judgment.films)),
        links=len(judgment.links),
        tags_changed=len(changed),
    )


async def _keep_held(repo: Repository, judgment: Judgment, before: Mapping[int, CompilationFilm]) -> Judgment:
    """暂停处理的影片不改标签, 原来的结果也留着: 恢复处理后才知道它的「合集」标签是这里加的."""
    held = await repo.held_metadata_ids(before)
    if not held:
        return judgment
    films = {film.metadata_id: film for film in judgment.films} | {film_id: before[film_id] for film_id in held}
    return replace(judgment, films=tuple(film for _, film in sorted(films.items())))


async def edit_link(repo: Repository, metadata_id: int, source: str, keep: bool | None) -> bool:
    """用户改一条收录关系, 影片标签随之更新. 参数与返回值见 ``Repository.edit_compilation``."""
    before = await repo.movie_compilations([metadata_id])
    if not await repo.edit_compilation(metadata_id, source, keep):
        return False
    library = await load_library(repo, [metadata_id])
    await _write_tags(repo, library, before, await repo.movie_compilations([metadata_id]))
    return True


async def _write_tags(
    repo: Repository, library: Library, before: Mapping[int, CompilationFilm], after: Mapping[int, CompilationFilm]
) -> list[MetadataFacetChange]:
    changes: list[MetadataFacetChange] = []
    for film in library.films:
        current = library.tags[film.id]
        tags = _new_tags(film, current.tags, before.get(film.id), after.get(film.id))
        if tags != current.tags and not current.locked:
            changes.append(MetadataFacetChange(metadata_id=film.id, before=list(tags), after=list(current.tags)))
    held = await repo.held_metadata_ids([change.metadata_id for change in changes])
    return await repo.set_film_tags(
        [change for change in changes if change.metadata_id not in held], source=TaskType.COMPILATION_SYNC.value
    )


def _new_tags(
    film: LibraryFilm, tags: tuple[str, ...], before: CompilationFilm | None, after: CompilationFilm | None
) -> tuple[str, ...]:
    new = compilation_tag(after) if after is not None else None
    stale = set(OWN_TAGS)
    added = before is not None and compilation_tag(before) == COMPILATION_TAG
    if added and not is_compilation(film.title, film.runtime):  # 按标题与片长也该带时, 不因名单没了而去掉
        stale.add(COMPILATION_TAG)
    kept = tuple(tag for tag in tags if tag == new or tag not in stale)
    return kept if new is None or new in kept else (*kept, new)


def _convert(page: Sequence[CompilationFilmRow]) -> list[LibraryFilm]:
    return [_film(row) for row in page]


def _film(row: CompilationFilmRow) -> LibraryFilm:
    """标题与简介取网站快照的原文: 库里的可能译过; 旧 NFO 不作依据."""
    parsed: object = json.loads(row.raw) if row.raw else {}
    snapshots = {
        site: snapshot
        for site, snapshot in current_sources(parsed if isinstance(parsed, dict) else {}).items()
        if isinstance(snapshot, Mapping) and site.split(":", 1)[0] != SiteName.LOCAL_NFO
    }
    chosen = snapshots.get(row.field_sources.get("title", ""), {})
    plots = dict.fromkeys(text for snapshot in snapshots.values() if (text := _text(snapshot.get("plot"))))
    return LibraryFilm(
        id=row.id,
        number=row.number,
        title=_text(chosen.get("title")) or row.title or "",
        release=row.release,
        runtime=row.runtime,
        studio=row.studio or "",
        series=row.series or "",
        actors=row.actors,
        plots=tuple(plots),
    )


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""
