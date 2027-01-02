"""把各路依据合成结论: 哪些影片是合集、各收录了什么. 纯计算, 输入相同结果必然相同.

依据按可靠程度取舍: 用户的决定最大, 其次声纹, 再次网站写明 (avbase 名单、商品简介), 都没有时才反推.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date

from ..aggregate.special_edition import is_compilation
from ..crawlers.series_kinds import has_compilation_keyword, is_bonus_disc_pack
from ..utils.name_key import match_key
from .avbase import AvbaseWork, WorkRef, pick_work
from .infer import SeriesIndex
from .kinds import CompilationKind, LinkBasis
from .models import (
    USER_ONLY,
    Judgment,
    LibraryFilm,
    Link,
    ReissuePair,
    SoundResult,
    UserEdit,
    is_tentative,
    summarize,
)
from .numbers import number_key, split_label
from .overlap import forms_of, overlaps_of
from .plot import PlotSources, parse_plot
from .relations import ChildrenKind, ChildrenVerdict, classify_children

__all__ = ["NEAR_DAYS", "RULES_VERSION", "judge", "signature_with_rules"]

RECUT_RATIO = 0.75
"""只收录一部、且片长不超过原片这个比例的算重新剪辑; 更长的是同一部片换番号再卖."""

NEAR_DAYS = 60
"""短片与本片几乎同时上架时日期分不出先后: 晚于本片不超过这么多天的, 按同一对品番的多数定方向."""

RULES_VERSION = "6"
"""判定规则有改动、已有结果要重算时增加. (fork) 4: 装上后即跑一次, 给系列清单补日文标题. 6: 内容已在库的标记与配信短片."""


def signature_with_rules(signature: str) -> str:
    """片库增减标识并上规则版本, 两者任一变化都要重算."""
    return f"{signature}:{RULES_VERSION}"


@dataclass
class _Library:
    films: Sequence[LibraryFilm]
    works: Mapping[int, AvbaseWork]
    verdicts: Mapping[int, ChildrenVerdict]
    by_number: Mapping[str, Sequence[AvbaseWork]]
    unchecked: Collection[str] | None = None
    by_key: dict[str, LibraryFilm] = field(default_factory=dict)
    votes: Counter[tuple[str, str]] = field(default_factory=Counter)
    """(收录方品番, 名单品番) -> 按日期规则算收录的组数减去不算的组数. 分不出先后的组不计."""

    claimed: dict[str, set[str]] = field(default_factory=dict)
    """番号键 -> 把它写进 ``parents`` 的作品的番号键."""

    def __post_init__(self) -> None:
        """番号 -> 影片; 别名只在恰好指向一部片时才用, 本片番号优先.

        次序固定: 票数要按本片番号查发售日, 别名要按票数判断哪些算收录.
        """
        films = {film.id: film for film in self.films}
        own = {number_key(film.number): film for film in self.films}
        self.by_key.update(own)
        for works in self.by_number.values():
            for work in works:
                for parent in work.parents:
                    self.claimed.setdefault(parent.key, set()).add(work.key)
        self._count_votes(films)
        direct: dict[str, set[int]] = {}
        resold: dict[str, set[int]] = {}
        for metadata_id, verdict in self.verdicts.items():
            for ref in verdict.aliases:
                direct.setdefault(ref.key, set()).add(metadata_id)
            for ref in self._resold(films[metadata_id], verdict):
                resold.setdefault(ref.key, set()).add(metadata_id)
        aliases = resold | direct  # 有直接别名的番号不看换番号再卖的
        self.by_key.update(
            {key: films[next(iter(ids))] for key, ids in aliases.items() if len(ids) == 1 and key not in own}
        )

    def _count_votes(self, films: Mapping[int, LibraryFilm]) -> None:
        """同一番号的几个版本只投一次."""
        counted: set[str] = set()
        for metadata_id, verdict in self.verdicts.items():
            film = films[metadata_id]
            release = self.released(film)
            if not release or (key := number_key(film.number)) in counted:
                continue
            counted.add(key)
            for group in verdict.groups:
                dates = [found for ref in group if (found := self._date_of(ref))]
                if dates and not self._pending(group) and not _only_near_later(release, dates):
                    pair = split_label(film.number), split_label(group[0].number)
                    self.votes[pair] += 1 if len(self._not_later(group, release)) > 1 else -1

    def _resold(self, film: LibraryFilm, verdict: ChildrenVerdict) -> list[WorkRef]:
        """本片换番号再卖、落在名单分组里的 (同品番两次以上时不在 ``aliases``).

        站点也会把较晚的精选合集写成较早那部的 children. 因此本片自己不是合集、名单都查完了, 且对方晚于本片发售、页面
        没有任何 children、写了演员且不多于本片、片名没有合集字样时才认. 演员只比人数: 各站对同一人的写法不同.
        精选合集的页面可能没写名单: 有本片与本片名单之外的作品把它写成 ``parents`` 的也不认.
        """
        release = self.released(film)
        if any(self._pending(group) for group in verdict.groups) or self.listed(verdict, release, film.number):
            return []
        own = self.works.get(film.id)
        cast = max(len(own.actors) if own is not None else 0, len(film.actors), 1)
        family = {number_key(film.number), *(child.key for child in (own.children if own is not None else ()))}
        return [
            ref
            for group in verdict.groups
            for ref in group
            if _is_later(self.released_as(ref), release)
            and (page := self.work_of(ref)) is not None
            and classify_children(page.number, page.children).kind is ChildrenKind.NONE
            and 0 < len(page.actors) <= cast
            and not has_compilation_keyword(page.title)
            and self.claimed.get(ref.key, set()) <= family
        ]

    def find(self, number: str) -> LibraryFilm | None:
        return self.by_key.get(number_key(number))

    def work_of(self, ref: WorkRef) -> AvbaseWork | None:
        return pick_work(ref, self.by_number.get(ref.key, ()))

    def released(self, film: LibraryFilm, listed: str | None = None) -> str | None:
        """发售日先取站点的: 两部比先后要用同一个口径, 片库里的可能是配信日也可能是 DVD 日期.

        ``listed``: 别的作品的名单里给它写的发售日.
        """
        work = self.works.get(film.id)
        return (work.release if work is not None else None) or listed or film.release

    def released_as(self, ref: WorkRef) -> str | None:
        """站点上这个番号的发售日. 没写在名单里、前缀又对不上时, 才用只此一条的那部."""
        work = self.work_of(ref)
        guessed = work.release if work is not None else None
        return (guessed if work is not None and work.prefix == ref.prefix else None) or ref.release or guessed

    def listed(self, verdict: ChildrenVerdict | None, release: str | None, number: str) -> list[WorkRef]:
        """番号 ``number``、``release`` 发售的一部作品收录了名单里的哪些 (两部以上才算).

        站点把后来从它剪出来的短片也写在里面, 晚于它发售的不算; 相差不大的组按两个品番的票数定 (``_voted``). 有一条
        还没到站点查过发售日时先不下结论, 不贴上可能是错的标签.
        """
        for group in verdict.groups if verdict is not None else ():
            if self._pending(group):
                return []
            whole = self._voted(group, release, self.votes[split_label(number), split_label(group[0].number)])
            if whole is not None:
                if whole:
                    return list(group)
                continue
            if len(kept := self._not_later(group, release)) > 1:
                return kept
        return []

    def members(self, refs: Sequence[WorkRef], owner: LibraryFilm) -> list[WorkRef]:
        """``listed`` 的结果按片库换算: 简介写明剪自 ``owner`` 的去掉, 余下不足两部不同作品的不算收录.

        都是片库里同一部、而 ``owner`` 明显短于它时仍算: 是从它重新剪辑的.
        """
        kept = [ref for ref in refs if not self._recut_of(ref, owner)]
        works = {number_key(film.number) if (film := self.find(ref.number)) else ref.key for ref in kept}
        if len(works) > 1:
            return kept
        source = self.find(kept[0].number) if kept else None
        return kept if source is not None and _is_recut(owner, source) else []

    def lists(
        self, verdict: ChildrenVerdict, release: str | None, number: str, film: LibraryFilm, owner: LibraryFilm | None
    ) -> bool:
        """名单算作收录的里面有没有 ``film``. ``owner`` (名单所属的影片) 在库时按 ``members`` 换算."""
        refs = self.listed(verdict, release, number)
        if owner is not None:
            refs = self.members(refs, owner)
        return any(self._refers(ref.number, film) for ref in refs)

    def voted_out(self, verdict: ChildrenVerdict, release: str | None, number: str, film: LibraryFilm) -> bool:
        """``film`` 所在的那一组被票数判为不算."""
        return any(
            any(self._refers(ref.number, film) for ref in group)
            and self._voted(group, release, self.votes[split_label(number), split_label(group[0].number)]) is False
            for group in verdict.groups
        )

    def _refers(self, number: str, film: LibraryFilm) -> bool:
        found = self.find(number)
        return found is not None and number_key(found.number) == number_key(film.number)

    def _recut_of(self, ref: WorkRef, owner: LibraryFilm) -> bool:
        source = self.find(ref.number)
        if source is None or number_key(source.number) == number_key(owner.number):
            return False
        return any(
            (original := parse_plot(plot, source.number).recut_of) is not None and self._refers(original, owner)
            for plot in source.plots
        )

    def _pending(self, group: Sequence[WorkRef]) -> bool:
        """组里有条目还没到站点查过发售日."""
        return self.unchecked is not None and any(ref.release is None and ref.key in self.unchecked for ref in group)

    def _voted(self, group: Sequence[WorkRef], own: str | None, vote: int) -> bool | None:
        """票数定下的结论: 整组算或不算; ``None`` 是仍按日期.

        组里晚于 ``own`` 的都只晚 ``NEAR_DAYS`` 天以内才由票数决定. 判为不算时早于它的也须都在这个范围内: 早很多的
        是明确的收录依据. 日期解析不出来的不算相差不大.
        """
        if not own or not vote:
            return None
        dates = [found for ref in group if (found := self._date_of(ref))]
        if not _only_near_later(own, dates):
            return None
        if vote > 0:
            return True
        return False if all(_within_near_days(found, own) for found in dates if found <= own) else None

    def _not_later(self, group: Sequence[WorkRef], own: str | None) -> list[WorkRef]:
        """站内没有日期的: 同组有晚于它的就不算, 没有时跟着确知不晚的算; 一条日期也没有时, 只在关掉补查后照名单算."""
        dates = [self._date_of(ref) for ref in group]
        earlier = [ref for ref, date in zip(group, dates, strict=True) if date and own and date <= own]
        if any(_is_later(date, own) for date in dates):
            return earlier
        return list(group) if earlier or self.unchecked is None else []

    def _date_of(self, ref: WorkRef) -> str | None:
        """这个番号自己的发售日. 它是片库某部片的别名时不取那部片的: 站点把后来剪的短片也写成别名."""
        if release := self.released_as(ref):
            return release
        film = self.by_key.get(ref.key)
        return film.release if film is not None and number_key(film.number) == ref.key else None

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
    unchecked: Collection[str] | None = None,
    twins: Collection[ReissuePair] = (),
    splits: Collection[str] = (),
) -> Judgment:
    """``unchecked``: 名单里还没到 avbase 查过的番号 (``lookup.unchecked_members``); ``None`` 是关掉了补查.

    ``twins``: 系列清单里两部都在库的重发对. 它们之间没有别的收录依据时, 声纹对上只用来判内容是否已在库,
    不变成收录关系 (重发的不是合集). ``splits``: 清单里的分割版, 番号键.
    """
    by_number: dict[str, list[AvbaseWork]] = {}
    for work in works:
        by_number.setdefault(work.key, []).append(work)
    picked = {
        film.id: work for film in films if (work := _pick(film, by_number.get(number_key(film.number), []))) is not None
    }
    verdicts = {
        film.id: classify_children(film.number, picked[film.id].children) for film in films if film.id in picked
    }
    library = _Library(films, picked, verdicts, by_number, unchecked)
    links: dict[tuple[str, str], Link] = {}
    kinds: dict[int, CompilationKind] = {}
    _add_listed(films, library, links, kinds)
    _add_containers(films, library, links, kinds)
    pairs = _unlinked(twins, links, edits, library)
    ordinary, twin_sounds = _split_twin_sounds(sounds, pairs)
    _apply_sounds(links, ordinary, library)
    _apply_edits(links, edits, library)
    _kinds_from_links(kinds, links.values())
    _drop_refused(kinds, links.values(), library)
    _drop_bonus_packs(kinds, links.values(), library)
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
    judged = tuple(summarize(film_id, kind, grouped.get(film_id, [])) for film_id, kind in sorted(kinds.items()))
    return Judgment(
        films=judged,
        links=tuple(ordered),
        overlaps=overlaps_of(films, judged, ordered, pairs, twin_sounds),
        forms=forms_of(films, judged, splits),
    )


def _add_listed(
    films: Sequence[LibraryFilm],
    library: _Library,
    links: dict[tuple[str, str], Link],
    kinds: dict[int, CompilationKind],
) -> None:
    """每部片自己收录了哪些 (名单, 没有名单时反推), 以及它是不是合集."""
    index = SeriesIndex.build(films)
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


def _add_containers(
    films: Sequence[LibraryFilm],
    library: _Library,
    links: dict[tuple[str, str], Link],
    kinds: dict[int, CompilationKind],
) -> None:
    """从被收录的一方得知的关系."""
    for film in films:
        for link in _containers(film, library, library.by_number):
            if link.compilation_id == film.id:
                kinds[film.id] = CompilationKind.RECUT
            reverse = (link.source_key, link.compilation_key)
            if reverse in links:  # 简介已写明是它剪自对方, 站点记反了
                links[reverse] = replace(links[reverse], bases=links[reverse].bases | link.bases)
                continue
            _merge(links, link)


def _split_twin_sounds(
    sounds: Iterable[SoundResult], pairs: Collection[ReissuePair]
) -> tuple[list[SoundResult], dict[tuple[str, str], SoundResult]]:
    """(照常处理的声纹结果, 重发对两部之间的结果)."""
    ordinary: list[SoundResult] = []
    twin_sounds: dict[tuple[str, str], SoundResult] = {}
    both_ways = {(pair.later, pair.earlier) for pair in pairs} | {(pair.earlier, pair.later) for pair in pairs}
    for heard in sounds:
        key = (heard.compilation_key, heard.source_key)
        if key in both_ways:
            twin_sounds[key] = heard
            if heard.matched:  # 没对上的照常用来降低反推出来的关系
                continue
        ordinary.append(heard)
    return ordinary, twin_sounds


def _kinds_from_links(kinds: dict[int, CompilationKind], links: Iterable[Link]) -> None:
    """收录了哪些只从被收录的一方得知 (合集自己的条目没查到), 或用户手动加的: 也算合集."""
    for link in links:
        if link.compilation_id is not None and link.compilation_id not in kinds and not is_tentative(link):
            kinds[link.compilation_id] = CompilationKind.SELECTION


def _unlinked(
    twins: Collection[ReissuePair],
    links: Mapping[tuple[str, str], Link],
    edits: Sequence[UserEdit],
    library: _Library,
) -> list[ReissuePair]:
    """两部之间没有收录关系的重发对: 网站写明的、用户确认或去掉过的都算有, 只靠反推的不算."""
    related = {key for key, link in links.items() if link.bases - {LinkBasis.INFERRED}}
    for edit in edits:
        source = library.find(edit.source_number) if edit.source_number else None
        related.add((edit.compilation_key, number_key(source.number) if source is not None else edit.source_key))
    return sorted(
        {pair for pair in twins if not {(pair.later, pair.earlier), (pair.earlier, pair.later)} & related},
        key=lambda pair: (pair.later, pair.earlier),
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


def _drop_bonus_packs(kinds: dict[int, CompilationKind], links: Iterable[Link], library: _Library) -> None:
    """附赠总集编碟的两碟装是普通片: 不记成合集 (查实的收录关系照留). 用户手动确认过收录的除外."""
    kept = {link.compilation_id for link in links if LinkBasis.USER in link.bases and not link.removed}
    for film in library.films:
        if film.id not in kept and is_bonus_disc_pack(film.title):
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
    if members := library.members(library.listed(verdict, library.released(film), film.number), film):
        for position, ref in enumerate(members):
            _merge(links, _member(film, library, ref, position, LinkBasis.AVBASE))
        # 名单里有片库的完整影片, 说明是从原片里剪的; 单独卖的短片不会以自己的番号进片库
        kind = (
            CompilationKind.SELECTION
            if any(link.source_id is not None for link in links.values())
            else CompilationKind.CLIPS
        )
        if len(links) == 1:  # 几条都是同一部 (``_Library.members``)
            kind = CompilationKind.RECUT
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
            if source is None or source.id == film.id or _is_later(library.released(source), library.released(film)):
                continue
            if _is_recut(film, source):
                return [_member(film, library, ref, 0, LinkBasis.AVBASE)], CompilationKind.RECUT
    return list(links.values()), kind


def _is_recut(film: LibraryFilm, source: LibraryFilm) -> bool:
    return bool(film.runtime and source.runtime and film.runtime <= source.runtime * RECUT_RATIO)


def _is_later(release: str | None, other: str | None) -> bool:
    return bool(release and other and release > other)


def _only_near_later(own: str, dates: Sequence[str]) -> bool:
    """有晚于 ``own`` 的, 且都只晚 ``NEAR_DAYS`` 天以内: 单凭日期分不出先后."""
    later = [found for found in dates if found > own]
    return bool(later) and all(_within_near_days(own, found) for found in later)


def _within_near_days(release: str, later: str) -> bool:
    try:
        return (date.fromisoformat(later) - date.fromisoformat(release)).days <= NEAR_DAYS
    except ValueError:
        return False


def _member(film: LibraryFilm, library: _Library, ref: WorkRef, position: int, basis: LinkBasis) -> Link:
    source = library.find(ref.number)
    if source is not None and source.id == film.id:
        source = None
    work = library.work_of(ref)
    return Link(
        compilation_number=film.number,
        compilation_id=film.id,
        source_number=source.number if source is not None else ref.number,
        source_id=source.id if source is not None else None,
        title=ref.title or (work.title if work is not None else ""),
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
    对方不在片库时没有片长可比, 方向反了就不算. 对方在片库时这里会决定它的标签, 与从它的名单判断同一个标准
    (``_Library.listed``), 它自己还没到站点查过时先不下结论; 名单算作收录的, 晚几天发售也不算方向反了.
    名单里这部所在的一组被票数判为不算时, 这里也不算.
    """
    work = library.works.get(film.id)
    if work is None:
        return []
    links: list[Link] = []
    for parent in work.parents:
        owner = library.by_key.get(parent.key)
        if owner is not None and owner.id == film.id:
            continue
        page = pick_work(parent, by_number.get(parent.key, ()))
        verdict = classify_children(parent.number, page.children if page is not None else ())
        if verdict.kind is ChildrenKind.MERGED and owner is not None and number_key(owner.number) != parent.key:
            owner = None  # 自己就收录了几部的不是别人的别名, 关系记在它自己名下
        if owner is not None and page is None and library.unchecked is not None:
            continue
        if owner is None:
            released = library.released_as(parent)
        else:
            released = library.released(owner, parent.release if number_key(owner.number) == parent.key else None)
        if _is_later(library.released(film), released) and not library.lists(
            verdict, released, parent.number, film, owner
        ):
            if owner is not None and _is_recut(film, owner):
                links.append(_member(film, library, parent, 0, LinkBasis.AVBASE))
            continue
        if verdict.kind is ChildrenKind.PARTS:
            continue
        if verdict.kind is ChildrenKind.NONE and owner is not None and library.unchecked is not None:
            continue
        if verdict.kind is ChildrenKind.ALIAS and not (owner is not None and _is_recut(owner, film)):
            continue
        if verdict.kind is ChildrenKind.MERGED:
            if library.voted_out(verdict, released, parent.number, film):
                continue
            if owner is not None and not library.members(library.listed(verdict, released, parent.number), owner):
                continue
        links.append(
            Link(
                compilation_number=owner.number if owner is not None else parent.number,
                compilation_id=owner.id if owner is not None else None,
                compilation_kind=CompilationKind.SELECTION if verdict.kind is ChildrenKind.MERGED else None,
                source_number=film.number,
                source_id=film.id,
                title=parent.title or (page.title if page is not None else ""),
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
        if owner is None or source is None or owner.id == source.id:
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
