"""要比哪些: 每部合集该与片库里的哪几部比. 纯计算."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass

from ...utils.name_key import match_key
from ..infer import MIN_RUNTIME
from ..kinds import CompilationKind
from ..models import CompilationFilm, LibraryFilm, Link

__all__ = ["SUSPECTS", "Candidates", "candidates_for"]

SUSPECTS = 12
"""没有名单时, 为一部合集去取声纹的影片最多几部. 已经取过声纹的不受此限."""


@dataclass(frozen=True, slots=True)
class Candidates:
    """一部合集可能收录的片, 都在片库里."""

    film: LibraryFilm
    linked: tuple[LibraryFilm, ...] = ()
    """名单、推断与「可能」里的."""
    suspects: tuple[LibraryFilm, ...] = ()
    """有共同演员、或同片商同系列, 且更早发售的, 最像的在前."""

    @property
    def to_take(self) -> tuple[LibraryFilm, ...]:
        """值得为它去取声纹的."""
        return (*self.linked, *self.suspects[:SUSPECTS])


def candidates_for(
    films: Sequence[LibraryFilm],
    compilations: Iterable[CompilationFilm],
    links: Iterable[Link],
    asked: Collection[int] = (),
) -> list[Candidates]:
    """短片合并的原片不会在片库里, 不列. ``asked``: 用户要求核对的影片, 没判成合集的也列, 排在最前."""
    by_id = {film.id: film for film in films}
    kinds = {film.metadata_id: film.kind for film in compilations}
    linked: dict[int, list[Link]] = {}
    for link in links:
        if link.compilation_id is not None and link.source_id is not None and not link.removed:
            linked.setdefault(link.compilation_id, []).append(link)
    wanted = [i for i in kinds if i not in asked and kinds[i] is not CompilationKind.CLIPS]
    out: list[Candidates] = []
    for metadata_id in (*asked, *wanted):
        film = by_id.get(metadata_id)
        if film is None:
            continue
        sources = sorted(linked.get(metadata_id, []), key=lambda link: (link.candidate, link.position, link.source_key))
        known = tuple(by_id[link.source_id] for link in sources if link.source_id in by_id)
        recut = kinds.get(metadata_id) is CompilationKind.RECUT and known
        out.append(Candidates(film, known, () if recut else _suspects(film, films, {source.id for source in known})))
    return out


def _suspects(film: LibraryFilm, films: Sequence[LibraryFilm], known: Collection[int]) -> tuple[LibraryFilm, ...]:
    if not film.release:
        return ()
    cast = {match_key(name) for name in film.actors}
    line = (match_key(film.studio), match_key(film.series))
    ranked: list[tuple[bool, bool, int, str, LibraryFilm]] = []
    for other in films:
        if other.id == film.id or other.id in known or not other.release or other.release >= film.release:
            continue
        if (other.runtime or 0) >= max(MIN_RUNTIME, film.runtime or 0):  # 更长的不会整段收录在里面
            continue
        same_studio = bool(line[0]) and match_key(other.studio) == line[0]
        same_series = same_studio and bool(line[1]) and match_key(other.series) == line[1]
        shared = len(cast & {match_key(name) for name in other.actors})
        if shared or same_series:
            ranked.append((same_series, same_studio, shared, other.release, other))
    ranked.sort(key=lambda item: item[:4], reverse=True)
    return tuple(item[4] for item in ranked)
