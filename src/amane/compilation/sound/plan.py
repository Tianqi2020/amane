"""要比哪些: 每部合集该与片库里的哪几部比. 纯计算."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass

from ...utils.name_key import match_key
from ..infer import MIN_RUNTIME
from ..kinds import CompilationKind, LinkBasis
from ..models import CompilationFilm, LibraryFilm, Link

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
) -> list[Candidates]:
    """短片合并的原片不会在片库里, 不列. ``asked``: 用户要求核对的影片, 没判成合集的也列, 排在最前."""
    from ...crawlers.series_kinds import is_bonus_disc_pack  # (fork)

    by_id = {film.id: film for film in films}
    kinds = {film.metadata_id: film.kind for film in compilations}
    linked: dict[int, list[Link]] = {}
    for link in links:
        if link.compilation_id is not None and link.source_id is not None and not link.removed:
            linked.setdefault(link.compilation_id, []).append(link)
    wanted = [i for i in kinds if i not in asked and kinds[i] is not CompilationKind.CLIPS]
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
        recut = kinds.get(metadata_id) is CompilationKind.RECUT and known
        out.append(Candidates(film, known) if recut else _with_suspects(film, films, known))
    return out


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
