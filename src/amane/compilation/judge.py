"""把各路依据合成结论: 哪些影片是合集、各收录了什么. 纯计算, 输入相同结果必然相同.

依据按可靠程度取舍: 用户的决定最大, 其次声纹, 再次网站写明 (avbase 名单、商品简介), 都没有时才反推.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace

from ..aggregate.special_edition import is_compilation
from ..utils.name_key import match_key
from .avbase import AvbaseWork, WorkRef
from .infer import SeriesIndex
from .kinds import CompilationKind, LinkBasis
from .models import USER_ONLY, Judgment, LibraryFilm, Link, SoundResult, UserEdit, is_tentative, summarize
from .numbers import number_key
from .plot import PlotSources, parse_plot
from .relations import ChildrenKind, ChildrenVerdict, classify_children

__all__ = ["judge"]

RECUT_RATIO = 0.75
"""只收录一部、且片长不超过原片这个比例的算重新剪辑; 更长的是同一部片换番号再卖."""


@dataclass
class _Library:
    films: Sequence[LibraryFilm]
    works: Mapping[int, AvbaseWork]
    verdicts: Mapping[int, ChildrenVerdict]
    by_key: dict[str, LibraryFilm] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """番号 -> 影片; 别名只在恰好指向一部片时才用, 本片番号优先."""
        aliases: dict[str, set[int]] = {}
        films = {film.id: film for film in self.films}
        for metadata_id, verdict in self.verdicts.items():
            for ref in verdict.aliases:
                aliases.setdefault(ref.key, set()).add(metadata_id)
        self.by_key.update({key: films[next(iter(ids))] for key, ids in aliases.items() if len(ids) == 1})
        self.by_key.update({number_key(film.number): film for film in self.films})

    def find(self, number: str) -> LibraryFilm | None:
        return self.by_key.get(number_key(number))

    def titled(self, title: str, like: LibraryFilm) -> LibraryFilm | None:
        """片名相同且与合集有共同演员的影片; 对得上几部时不取."""
        wanted = match_key(title)
        cast = {match_key(name) for name in like.actors}
        found = [
            film
            for film in self.films
            if film.id != like.id
            and match_key(film.title).startswith(wanted)
            and cast & {match_key(name) for name in film.actors}
        ]
        return found[0] if len(found) == 1 else None


def judge(
    films: Sequence[LibraryFilm],
    works: Iterable[AvbaseWork],
    edits: Sequence[UserEdit] = (),
    sounds: Iterable[SoundResult] = (),
) -> Judgment:
    by_number: dict[str, list[AvbaseWork]] = {}
    for work in works:
        by_number.setdefault(work.key, []).append(work)
    picked = {
        film.id: work for film in films if (work := _pick(film, by_number.get(number_key(film.number), []))) is not None
    }
    verdicts = {
        film.id: classify_children(film.number, picked[film.id].children) for film in films if film.id in picked
    }
    library = _Library(films, picked, verdicts)
    index = SeriesIndex.build(films)
    links: dict[tuple[str, str], Link] = {}
    kinds: dict[int, CompilationKind] = {}
    for film in films:
        found, kind = _sources(film, library)
        if not found:
            found = _inferred(film, index)
            if any(not link.candidate for link in found):
                kind = CompilationKind.SELECTION
        if kind is None and is_compilation(film.title, film.runtime):
            kind = CompilationKind.SELECTION
        if kind is not None:
            kinds[film.id] = kind
        for link in found:
            _merge(links, link)
    for film in films:
        for link in _containers(film, library, by_number):
            if link.compilation_id == film.id:
                kinds[film.id] = CompilationKind.RECUT
            reverse = (link.source_key, link.compilation_key)
            if reverse in links:  # 简介已写明是它剪自对方, 站点记反了
                links[reverse] = replace(links[reverse], bases=links[reverse].bases | link.bases)
                continue
            _merge(links, link)
    _apply_sounds(links, sounds, library)
    _apply_edits(links, edits, library)
    for link in links.values():
        # 收录了哪些只从被收录的一方得知 (合集自己的条目没查到), 或用户手动加的
        if link.compilation_id is not None and link.compilation_id not in kinds and not is_tentative(link):
            kinds[link.compilation_id] = CompilationKind.SELECTION
    _drop_refused(kinds, links.values(), library)
    ordered = sorted(
        (
            replace(link, compilation_kind=kinds.get(link.compilation_id)) if link.compilation_id is not None else link
            for link in links.values()
        ),
        key=lambda link: (link.compilation_key, link.position, link.source_key),
    )
    grouped: dict[int, list[Link]] = {}
    for link in ordered:
        if link.compilation_id is not None:
            grouped.setdefault(link.compilation_id, []).append(link)
    return Judgment(
        films=tuple(summarize(film_id, kind, grouped.get(film_id, [])) for film_id, kind in sorted(kinds.items())),
        links=tuple(ordered),
    )


def _drop_refused(kinds: dict[int, CompilationKind], links: Iterable[Link], library: _Library) -> None:
    """名单被用户全部去掉, 或反推的原片声纹一部也没对上, 标题也不像合集的影片不再算合集."""
    refused: dict[int, bool] = {}
    for link in links:
        if link.compilation_id is not None:
            against = link.removed or (link.unheard and is_tentative(link))
            refused[link.compilation_id] = refused.get(link.compilation_id, True) and against
    for film in library.films:
        if refused.get(film.id) and not is_compilation(film.title, film.runtime):
            kinds.pop(film.id, None)


def _pick(film: LibraryFilm, works: Sequence[AvbaseWork]) -> AvbaseWork | None:
    """同一番号有几条 (不同片商撞号) 时取标题相同的那条; 分不出就不用."""
    if len(works) <= 1:
        return works[0] if works else None
    title = match_key(film.title)
    same = [work for work in works if title and match_key(work.title)[:_TITLE_HEAD] == title[:_TITLE_HEAD]]
    return same[0] if len(same) == 1 else None


_TITLE_HEAD = 12
"""比片名只比开头: 末尾常带演员名, 各站写法不同."""


def _sources(film: LibraryFilm, library: _Library) -> tuple[list[Link], CompilationKind | None]:
    """网站写明的收录名单与由此定下的种类."""
    links: dict[tuple[str, str], Link] = {}
    verdict = library.verdicts.get(film.id)
    kind: CompilationKind | None = None
    if verdict is not None and verdict.kind is ChildrenKind.MERGED:
        for position, ref in enumerate(verdict.members):
            _merge(links, _member(film, library, ref, position, LinkBasis.AVBASE))
        # 名单里有片库的完整影片, 说明是从原片里剪的; 单独卖的短片不会以自己的番号进片库
        kind = (
            CompilationKind.SELECTION
            if any(link.source_id is not None for link in links.values())
            else CompilationKind.CLIPS
        )
    for plot in film.plots:
        parsed = parse_plot(plot, film.number)
        if parsed.recut_of is not None:
            _merge(links, _member(film, library, WorkRef(parsed.recut_of), 0, LinkBasis.PLOT))
            return list(links.values()), CompilationKind.RECUT
        for link in _plot_members(film, library, parsed, len(links)):
            _merge(links, link)
            kind = kind or CompilationKind.SELECTION
    if verdict is not None and verdict.kind is ChildrenKind.ALIAS and not links:
        for ref in verdict.aliases:
            source = library.find(ref.number)
            if source is not None and source.id != film.id and _is_recut(film, source):
                return [_member(film, library, ref, 0, LinkBasis.AVBASE)], CompilationKind.RECUT
    return list(links.values()), kind


def _is_recut(film: LibraryFilm, source: LibraryFilm) -> bool:
    return bool(film.runtime and source.runtime and film.runtime <= source.runtime * RECUT_RATIO)


def _is_later(film: LibraryFilm, other: LibraryFilm) -> bool:
    return bool(film.release and other.release and film.release > other.release)


def _member(film: LibraryFilm, library: _Library, ref: WorkRef, position: int, basis: LinkBasis) -> Link:
    source = library.find(ref.number)
    if source is not None and source.id == film.id:
        source = None
    return Link(
        compilation_number=film.number,
        compilation_id=film.id,
        source_number=source.number if source is not None else ref.number,
        source_id=source.id if source is not None else None,
        title=ref.title,
        position=position,
        bases=frozenset({basis}),
    )


def _plot_members(film: LibraryFilm, library: _Library, parsed: PlotSources, start: int) -> list[Link]:
    refs = [WorkRef(number) for number in parsed.numbers]
    for title in parsed.titles:
        source = library.titled(title, film)
        refs.append(WorkRef(source.number if source is not None else "", title=title))
    return [
        _member(film, library, ref, start + offset, LinkBasis.PLOT)
        if ref.number
        else Link(film.number, "", compilation_id=film.id, title=ref.title, position=start + offset, bases=_PLOT_ONLY)
        for offset, ref in enumerate(refs)
    ]


_PLOT_ONLY = frozenset({LinkBasis.PLOT})


def _inferred(film: LibraryFilm, index: SeriesIndex) -> list[Link]:
    result = index.infer(film)
    return [
        Link(
            compilation_number=film.number,
            compilation_id=film.id,
            source_number=source.number,
            source_id=source.id,
            position=position,
            bases=frozenset({LinkBasis.INFERRED}),
            candidate=bool(result.candidates),
        )
        for position, source in enumerate(result.inferred or result.candidates)
    ]


def _containers(film: LibraryFilm, library: _Library, by_number: Mapping[str, Sequence[AvbaseWork]]) -> list[Link]:
    """收录了这部片的合集 (``parents``).

    站点也把「DVD 与从它剪出来的配信短版」记成前者收录后者. 收录方反而更早发售时方向是反的: 这部明显更短就是对方的
    重新剪辑, 长度相近则是同一部片换番号再卖, 不算. 对方只收录这一部时同样是换番号再卖.
    """
    work = library.works.get(film.id)
    if work is None:
        return []
    links: list[Link] = []
    for parent in work.parents:
        owner = library.by_key.get(parent.key)
        if owner is not None and owner.id == film.id:
            continue
        if owner is not None and _is_later(film, owner):
            if _is_recut(film, owner):
                links.append(_member(film, library, parent, 0, LinkBasis.AVBASE))
            continue
        kind: CompilationKind | None = None
        known = [w for w in by_number.get(parent.key, []) if w.prefix == parent.prefix]
        if known:
            verdict = classify_children(parent.number, known[0].children)
            if verdict.kind is ChildrenKind.ALIAS and not (owner is not None and _is_recut(owner, film)):
                continue
            kind = CompilationKind.SELECTION if verdict.kind is ChildrenKind.MERGED else None
        links.append(
            Link(
                compilation_number=owner.number if owner is not None else parent.number,
                compilation_id=owner.id if owner is not None else None,
                compilation_kind=kind,
                source_number=film.number,
                source_id=film.id,
                title=parent.title or (known[0].title if known else ""),
                position=_AFTER_LIST,
                bases=frozenset({LinkBasis.AVBASE}),
            )
        )
    return links


_AFTER_LIST = 1000
"""只从被收录的一方得知的关系没有次序, 排在名单之后."""


def _merge(links: dict[tuple[str, str], Link], link: Link) -> None:
    key = (link.compilation_key, link.source_key)
    known = links.get(key)
    if known is None:
        links[key] = link
        return
    links[key] = replace(
        known,
        bases=known.bases | link.bases,
        candidate=known.candidate and link.candidate,
        source_id=known.source_id if known.source_id is not None else link.source_id,
        compilation_id=known.compilation_id if known.compilation_id is not None else link.compilation_id,
        title=known.title or link.title,
        position=min(known.position, link.position),
    )


def _apply_sounds(links: dict[tuple[str, str], Link], sounds: Iterable[SoundResult], library: _Library) -> None:
    """对上的算已证实, 名单里没有的也补上; 没对上的, 只靠反推的降为「可能」, 网站写明的不动."""
    for heard in sounds:
        key = (heard.compilation_key, heard.source_key)
        known = links.get(key)
        if not heard.matched:
            if known is not None:
                links[key] = replace(known, unheard=True, candidate=True)
            continue
        owner, source = library.by_key.get(heard.compilation_key), library.by_key.get(heard.source_key)
        if owner is None or source is None:
            continue
        link = known or Link(owner.number, source.number, owner.id, source.id, position=_AFTER_LIST)
        links[key] = replace(link, bases=link.bases | {LinkBasis.SOUND}, candidate=False, spans=heard.spans)


def _apply_edits(links: dict[tuple[str, str], Link], edits: Sequence[UserEdit], library: _Library) -> None:
    for edit in edits:
        # 当时不在库里的片后来可能以别的番号入库, 先按现在的片库换算
        source = library.find(edit.source_number) if edit.source_number else None
        key = (edit.compilation_key, number_key(source.number) if source is not None else edit.source_key)
        known = links.get(key)
        if known is not None:
            links[key] = known.confirmed() if edit.keep else replace(known, removed=True)
        elif edit.keep and (owner := library.by_key.get(edit.compilation_key)) is not None:
            links[key] = Link(
                compilation_number=owner.number,
                compilation_id=owner.id,
                source_number=source.number if source is not None else edit.source_number,
                source_id=source.id if source is not None else None,
                position=_AFTER_LIST,
                bases=USER_ONLY,
            )
