"""要比哪些: 每部合集该与片库里的哪几部比. 纯计算."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass

from ...crawlers.series_kinds import is_bonus_disc_pack  # (fork)
from ...utils.name_key import match_key
from ..infer import MIN_RUNTIME
from ..kinds import CompilationKind, LinkBasis
from ..models import CompilationFilm, LibraryFilm, Link
from ..overlap import SHORT_SECONDS

__all__ = ["SUSPECTS", "Candidates", "candidates_for"]

SUSPECTS = 12
"""名单之外, 为一部合集去取声纹的影片最多几部. 已经取过声纹的不受此限."""


@dataclass(frozen=True, slots=True)
class Candidates:
    """一部合集可能收录的片, 都在片库里."""

    film: LibraryFilm
    linked: tuple[LibraryFilm, ...] = ()
    """名单、推断与「可能」里的."""
    suspects: tuple[LibraryFilm, ...] = ()
    """有共同演员、或同片商同系列, 且更早发售的, 最像的在前."""
    likely: int = 0
    """``suspects`` 的前几部值得为它去取声纹; 其余的只在已经取过声纹时才比."""

    @property
    def to_take(self) -> tuple[LibraryFilm, ...]:
        return (*self.linked, *self.suspects[: self.likely])


def candidates_for(
    films: Sequence[LibraryFilm],
    compilations: Iterable[CompilationFilm],
    links: Iterable[Link],
    asked: Collection[int] = (),
    twins: Sequence[tuple[int, int]] = (),
) -> list[Candidates]:
    """``asked``: 用户要求核对的影片, 没判成合集的也列, 排在最前.

    短片合并只比名单里已在库的短原片 (内容已在库的判定要用), 不猜; 一部都没有的不列.
    ``twins``: 系列清单里两部都在库的重发对 (后发的, 原片), 后发的与原片比.
    """
    by_id = {film.id: film for film in films}
    kinds = {film.metadata_id: film.kind for film in compilations}
    linked: dict[int, list[Link]] = {}
    for link in links:
        if link.compilation_id is not None and link.source_id is not None and not link.removed:
            linked.setdefault(link.compilation_id, []).append(link)
    wanted = [i for i in kinds if i not in asked]
    # (fork) 附赠总集编碟的两碟装不记成合集, 赠品碟仍要比声纹: 否则换声纹或升版本后收录关系没了就再也找不回来.
    # 凡有声纹依据收录关系的收录方都照样重比
    wanted += [
        film.id
        for film in films
        if film.id not in kinds
        and film.id not in asked
        and (is_bonus_disc_pack(film.title) or any(LinkBasis.SOUND in link.bases for link in linked.get(film.id, ())))
    ]
    out: list[Candidates] = []
    for metadata_id in (*asked, *wanted):
        film = by_id.get(metadata_id)
        if film is None:
            continue
        sources = sorted(linked.get(metadata_id, []), key=lambda link: (link.candidate, link.position, link.source_key))
        known = tuple(by_id[link.source_id] for link in sources if link.source_id in by_id)
        if kinds.get(metadata_id) is CompilationKind.CLIPS and metadata_id not in asked:
            if short := tuple(source for source in known if _is_short(source)):
                out.append(Candidates(film, short))
            continue
        recut = kinds.get(metadata_id) is CompilationKind.RECUT and known
        out.append(Candidates(film, known) if recut else _with_suspects(film, films, known))
    return _with_twins(out, by_id, twins)


def _is_short(film: LibraryFilm) -> bool:
    if film.file_seconds is not None:
        return film.file_seconds <= SHORT_SECONDS
    return film.runtime is not None and film.runtime * 60 <= SHORT_SECONDS


def _with_twins(
    found: list[Candidates], by_id: Mapping[int, LibraryFilm], twins: Sequence[tuple[int, int]]
) -> list[Candidates]:
    """重发对并进计划: 后发的那部已经在里面的, 原片补进它的 ``linked``."""
    places = {entry.film.id: index for index, entry in enumerate(found)}
    for later_id, earlier_id in twins:
        later, earlier = by_id.get(later_id), by_id.get(earlier_id)
        if later is None or earlier is None or later_id == earlier_id:
            continue
        index = places.get(later_id)
        if index is None:
            places[later_id] = len(found)
            found.append(Candidates(later, (earlier,)))
            continue
        entry = found[index]
        if any(item.id == earlier_id for item in entry.linked):
            continue
        rest = tuple(item for item in entry.suspects if item.id != earlier_id)
        likely = entry.likely - sum(item.id == earlier_id for item in entry.suspects[: entry.likely])
        found[index] = Candidates(entry.film, (*entry.linked, earlier), rest, likely)
    return found


def _with_suspects(film: LibraryFilm, films: Sequence[LibraryFilm], known: tuple[LibraryFilm, ...]) -> Candidates:
    """合集多半只收同一片商的片; 合集自己的片商是另一个牌子时, 看已知的原片是哪家的."""
    if not film.release:
        return Candidates(film, known)
    cast = {match_key(name) for name in film.actors}
    line = (match_key(film.studio), match_key(film.series))
    studios = {match_key(item.studio) for item in (film, *known) if item.studio}
    listed = {item.id for item in (film, *known)}
    ranked: list[tuple[bool, bool, int, str, LibraryFilm]] = []
    for other in films:
        if other.id in listed or not other.release or other.release >= film.release:
            continue
        if (other.runtime or 0) >= max(MIN_RUNTIME, film.runtime or 0):  # 更长的不会整段收录在里面
            continue
        studio = match_key(other.studio)
        same_studio = studio in studios
        same_series = all(line) and (studio, match_key(other.series)) == line
        shared = len(cast & {match_key(name) for name in other.actors})
        if shared or same_series:
            ranked.append((same_series, same_studio, shared, other.release, other))
    ranked.sort(key=lambda item: item[:4], reverse=True)
    likely = sum(item[1] for item in ranked) or (0 if known else len(ranked))
    return Candidates(film, known, tuple(item[4] for item in ranked), min(likely, SUSPECTS))
