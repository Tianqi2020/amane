"""(fork) 哪些影片的内容已经在库里别的影片里, 哪些是配信短片. 纯计算, 与判定同一轮从头算. 见 ``docs/dev/compilation.md``.

依据按强弱取第一种: 声纹对上的各段 (两部都有实测时长) > 用户确认 > 网站写明; 只靠推断与「可能」的关系不参与.
弃置不在这里看: 全部算出来存下, 读的时候滤掉 (弃置不会触发重算).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise

from ..parsing.file_info import ContentType
from .kinds import (
    PRESENCE_ORDER,
    STATED_BASES,
    CompilationKind,
    FilmForm,
    LinkBasis,
    LinkLevel,
    OverlapBasis,
    OverlapPresence,
    OverlapRelation,
)
from .models import (
    CompilationFilm,
    Coverage,
    FormVerdict,
    LibraryFilm,
    Link,
    Overlap,
    ReissuePair,
    SoundResult,
)
from .numbers import number_key

__all__ = [
    "GAP_MAX",
    "SHORT_SECONDS",
    "UNMATCHED_MAX",
    "coverage_of",
    "describe",
    "forms_of",
    "overlaps_of",
    "strongest",
]

SHORT_SECONDS = 3600
"""实测不超过这么长的算短片."""
UNMATCHED_MAX = 300
"""「被包含」: 没对上的合计 (含开头结尾) 不超过这么多秒."""
GAP_MAX = 120
"""「被包含」: 中间 (不含开头结尾) 没有超过这么多秒的连续空档."""

Span = tuple[int, int, int]


@dataclass(frozen=True, slots=True)
class _Side:
    """一部片在一对声纹里被对上的情况."""

    unmatched: float
    gap: float
    ratio: float

    @property
    def inside(self) -> bool:
        return self.unmatched <= UNMATCHED_MAX and self.gap <= GAP_MAX


def _merged(intervals: Iterable[tuple[float, float]], limit: float | None) -> list[tuple[float, float]]:
    """并掉重叠的区间, 截到 [0, ``limit``]."""
    out: list[tuple[float, float]] = []
    for begin, end in sorted(intervals):
        begin = max(begin, 0)
        if limit is not None:
            end = min(end, limit)
        if end <= begin:
            continue
        if out and begin <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((begin, end))
    return out


def _side(seconds: float, intervals: Iterable[tuple[float, float]]) -> _Side:
    merged = _merged(intervals, seconds)
    covered = sum(end - begin for begin, end in merged)
    gap = max((later[0] - earlier[1] for earlier, later in pairwise(merged)), default=0)
    return _Side(max(seconds - covered, 0), gap, min(covered / seconds, 1.0))


def coverage_of(film_seconds: float | None, spans: Iterable[Span]) -> Coverage:
    """合集一方被 ``spans`` (合集里起点, 终点, 原片里起点) 盖住多少. 几部原片的段可以一起给."""
    merged = _merged(((begin, end) for begin, end, _ in spans), film_seconds or None)
    covered = float(sum(end - begin for begin, end in merged))
    if not film_seconds:
        return Coverage(film_seconds, covered, None, None)
    return Coverage(film_seconds, covered, max(film_seconds - covered, 0.0), min(covered / film_seconds, 1.0))


def strongest(rows: Iterable[Overlap]) -> list[Overlap]:
    """最强的在前: 按 ``PRESENCE_ORDER``, 同级按对方番号."""
    return sorted(rows, key=lambda row: (PRESENCE_ORDER.index(row.presence), row.other_number, row.other_id))


def describe(row: Overlap, *, covering: bool = False) -> str:
    """中文短句, 给工作记录用. ``covering``: 从包含的一方说, 这时 ``row.other_number`` 须是被标那部的番号."""
    number = row.other_number
    if row.presence is OverlapPresence.SAME:
        return f"与 {number} 内容相同"
    if row.relation is OverlapRelation.REISSUE_OF and row.presence is OverlapPresence.POSSIBLE:
        return f"可能与 {number} 相同"
    if covering:
        text = {
            OverlapRelation.RECUT_OF: f"被剪成 {number}",
            OverlapRelation.EXCERPT_OF: f"收了 {number} 的内容",
            OverlapRelation.INCLUDED_IN: f"收录了 {number}",
            OverlapRelation.REISSUE_OF: f"包含 {number}",
        }[row.relation]
    else:
        text = {
            OverlapRelation.RECUT_OF: f"剪自 {number}",
            OverlapRelation.EXCERPT_OF: f"内容在 {number} 里",
            OverlapRelation.INCLUDED_IN: f"被 {number} 收录",
            OverlapRelation.REISSUE_OF: f"内容在 {number} 里",
        }[row.relation]
    return f"可能{text}" if row.presence is OverlapPresence.POSSIBLE else text


def _basis(link: Link) -> OverlapBasis:
    if LinkBasis.USER in link.bases:
        return OverlapBasis.USER
    return OverlapBasis.STATED if link.bases & STATED_BASES else OverlapBasis.SOUND


def _counts(link: Link) -> bool:
    return (
        not link.removed
        and not link.unheard
        and link.level is not LinkLevel.CANDIDATE
        and bool(link.bases - {LinkBasis.INFERRED})
    )


def _sides(owner: LibraryFilm, source: LibraryFilm, spans: Sequence[Span]) -> tuple[_Side, _Side] | None:
    """(合集一方, 原片一方); 缺时长或没有分段返回 ``None``."""
    if not spans or not owner.file_seconds or not source.file_seconds:
        return None
    return (
        _side(owner.file_seconds, ((begin, end) for begin, end, _ in spans)),
        _side(source.file_seconds, ((at, at + end - begin) for begin, end, at in spans)),
    )


def _row(
    marked: LibraryFilm,
    other: LibraryFilm,
    presence: OverlapPresence,
    relation: OverlapRelation,
    basis: OverlapBasis,
    side: _Side | None = None,
) -> Overlap:
    return Overlap(
        marked.id,
        other.id,
        other.number,
        presence,
        relation,
        basis,
        unmatched_seconds=side.unmatched if side is not None else None,
        longest_gap_seconds=side.gap if side is not None else None,
        covered_ratio=side.ratio if side is not None else None,
    )


def _is_short(film: LibraryFilm) -> bool:
    """实测时长测到了且是短片."""
    return film.file_seconds is not None and film.file_seconds <= SHORT_SECONDS


def _linked(owner: LibraryFilm, source: LibraryFilm, link: Link, kind: CompilationKind | None) -> list[Overlap]:
    """一条收录关系带来的标记. ``kind`` 为空 (收录方没记成合集) 时同精选总集编: 收录方不标."""
    markable = kind is CompilationKind.CLIPS or kind is CompilationKind.RECUT
    own = OverlapRelation.RECUT_OF if kind is CompilationKind.RECUT else OverlapRelation.EXCERPT_OF
    heard = _sides(owner, source, link.spans) if LinkBasis.SOUND in link.bases else None
    if heard is not None:
        whole, part = heard
        basis = OverlapBasis.SOUND
        if whole.inside and part.inside:
            if not markable:
                return []  # 两部互相包含: 哪部都不预选; 覆盖了多少由页头显示
            return [
                _row(owner, source, OverlapPresence.SAME, own, basis, whole),
                _row(source, owner, OverlapPresence.SAME, OverlapRelation.INCLUDED_IN, basis, part),
            ]
        found = []
        if whole.inside and markable:
            found.append(_row(owner, source, OverlapPresence.CANDIDATE, own, basis, whole))
        # 完整原片被精选摘录不该成为候选: 同网站写明那一支, 只标短片
        if part.inside and _is_short(source):
            found.append(_row(source, owner, OverlapPresence.CANDIDATE, OverlapRelation.INCLUDED_IN, basis, part))
        return found
    basis = _basis(link)
    if kind is CompilationKind.RECUT:
        # 没比过声纹就核不了「没对上与空档」, 用户确认过也只记可能
        return [_row(owner, source, OverlapPresence.POSSIBLE, own, basis)]
    # 别的种类方向不明: 只有短片被收录的样子才记; 完整原片被精选摘录不该标
    short = (
        _is_short(source)
        and source.file_seconds is not None
        and owner.file_seconds is not None
        and owner.file_seconds > source.file_seconds
    )
    if not short:
        return []
    return [_row(source, owner, OverlapPresence.POSSIBLE, OverlapRelation.INCLUDED_IN, basis)]


def _reissued(later: LibraryFilm, earlier: LibraryFilm, heard: SoundResult | None, flipped: bool) -> list[Overlap]:
    """重发对. ``flipped``: 声纹结果是按 (早的, 晚的) 存的."""
    relation = OverlapRelation.REISSUE_OF
    unsure = [
        _row(later, earlier, OverlapPresence.POSSIBLE, relation, OverlapBasis.CATALOG),
        _row(earlier, later, OverlapPresence.POSSIBLE, relation, OverlapBasis.CATALOG),
    ]
    if heard is None:
        return unsure
    if not heard.matched:
        return []
    owner, source = (earlier, later) if flipped else (later, earlier)
    sides = _sides(owner, source, heard.spans)
    if sides is None:
        return unsure
    whole, part = sides
    presence = OverlapPresence.SAME if whole.inside and part.inside else OverlapPresence.CANDIDATE
    found = []
    if whole.inside:
        found.append(_row(owner, source, presence, relation, OverlapBasis.SOUND, whole))
    if part.inside:
        found.append(_row(source, owner, presence, relation, OverlapBasis.SOUND, part))
    return found


def overlaps_of(
    films: Sequence[LibraryFilm],
    compilations: Iterable[CompilationFilm],
    links: Iterable[Link],
    twins: Collection[ReissuePair],
    twin_sounds: Mapping[tuple[str, str], SoundResult],
) -> tuple[Overlap, ...]:
    """``twins``: 没有收录关系的重发对; ``twin_sounds``: 它们比过的声纹, 键是 (合集键, 原片键)."""
    by_id = {film.id: film for film in films}
    by_key = {number_key(film.number): film for film in films}
    kinds = {item.metadata_id: item.kind for item in compilations}
    best: dict[tuple[int, int], Overlap] = {}

    def keep(rows: Iterable[Overlap]) -> None:
        for row in rows:
            key = (row.metadata_id, row.other_id)
            known = best.get(key)
            if known is None or PRESENCE_ORDER.index(row.presence) < PRESENCE_ORDER.index(known.presence):
                best[key] = row

    for link in links:
        if link.compilation_id is None or link.source_id is None or link.compilation_id == link.source_id:
            continue
        owner, source = by_id.get(link.compilation_id), by_id.get(link.source_id)
        if owner is None or source is None or not _counts(link):
            continue
        keep(_linked(owner, source, link, kinds.get(owner.id, link.compilation_kind)))
    for pair in sorted(twins, key=lambda item: (item.later, item.earlier)):
        later, earlier = by_key.get(pair.later), by_key.get(pair.earlier)
        if later is None or earlier is None or later.id == earlier.id:
            continue
        heard = twin_sounds.get((pair.later, pair.earlier))
        flipped = heard is None and (pair.earlier, pair.later) in twin_sounds
        if flipped:
            heard = twin_sounds[(pair.earlier, pair.later)]
        keep(_reissued(later, earlier, heard, flipped))
    return tuple(best[key] for key in sorted(best))


def forms_of(
    films: Sequence[LibraryFilm], compilations: Iterable[CompilationFilm], splits: Collection[str]
) -> tuple[FormVerdict, ...]:
    """配信短片: 实测不超过一小时、没有实体版、不是重新剪辑、不是分割版 (``splits`` 是番号键), 只认有码作品.

    有没有实体版见 ``LibraryFilm.physical_confirmed``: 只有 javdb 给出的不算 (单一来源不采用), 旧 NFO 不作证据 (A-16)."""
    recuts = {item.metadata_id for item in compilations if item.kind is CompilationKind.RECUT}
    return tuple(
        FormVerdict(film.id, FilmForm.DIGITAL_SHORT, film.file_seconds)
        for film in sorted(films, key=lambda item: item.id)
        if film.file_seconds is not None
        and film.file_seconds <= SHORT_SECONDS
        and not film.physical_confirmed
        and film.content_type == ContentType.CENSORED
        and film.id not in recuts
        and number_key(film.number) not in splits
    )
