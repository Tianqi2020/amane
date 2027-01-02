"""合集识别的数据形状. 主库仓库也用它们, 因此本模块不导入爬虫的规则模块与数据库 (那边反过来导入这里)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace

from ..parsing.file_info import ContentType
from ..utils.name_key import match_key
from .kinds import (
    CompilationKind,
    FilmForm,
    LinkBasis,
    LinkLevel,
    OverlapBasis,
    OverlapPresence,
    OverlapRelation,
    SourcePresence,
    level_of,
)
from .numbers import number_key

__all__ = [
    "USER_ONLY",
    "CompilationFilm",
    "Coverage",
    "FormVerdict",
    "Judgment",
    "LibraryFilm",
    "Link",
    "Overlap",
    "ReissuePair",
    "SoundResult",
    "UserEdit",
    "is_tentative",
    "summarize",
]

USER_ONLY = frozenset({LinkBasis.USER})


@dataclass(frozen=True, slots=True)
class Link:
    """一条收录关系. 合集与原片都可能不在库里 (``*_id`` 为空)."""

    compilation_number: str
    source_number: str
    """只知道片名时为空 (简介列了片名, 片库里没有这部)."""
    compilation_id: int | None = None
    source_id: int | None = None
    compilation_kind: CompilationKind | None = None
    """合集不在库里、也没查到它的名单时为空."""
    title: str = ""
    """对方不在库里时显示的片名."""
    position: int = 0
    bases: frozenset[LinkBasis] = frozenset()
    candidate: bool = False
    removed: bool = False
    """用户去掉的: 留着行以便恢复, 不计数、不显示在名单里."""
    spans: tuple[tuple[int, int, int], ...] = ()
    """声纹对上的各段: (合集里的起点, 终点, 原片里的起点), 单位秒."""
    unheard: bool = False
    """两部的声纹都有, 却没有对上."""

    @property
    def compilation_key(self) -> str:
        return number_key(self.compilation_number)

    @property
    def source_key(self) -> str:
        return number_key(self.source_number) or f"title:{match_key(self.title)}"

    @property
    def level(self) -> LinkLevel:
        level = level_of(self.bases)
        return LinkLevel.CANDIDATE if self.candidate and level is LinkLevel.INFERRED else level

    def confirmed(self) -> Link:
        """用户确认之后的样子."""
        return replace(self, bases=self.bases | USER_ONLY, removed=False)

    def undecided(self, *, removed: bool = False) -> Link | None:
        """用户去掉或撤销决定之后的样子; 没有别的依据时整条不要."""
        bases = self.bases - USER_ONLY
        return replace(self, bases=bases, removed=removed) if bases else None


@dataclass(frozen=True, slots=True)
class CompilationFilm:
    """片库里的一部合集."""

    metadata_id: int
    kind: CompilationKind
    total: int = 0
    in_library: int = 0
    level: LinkLevel | None = None
    """名单里最可靠的一条; 只知道是合集、没找到收录了什么时为空."""

    @property
    def presence(self) -> SourcePresence | None:
        if not self.total:
            return None
        if self.in_library == self.total:
            return SourcePresence.ALL
        return SourcePresence.SOME if self.in_library else SourcePresence.NONE


@dataclass(frozen=True, slots=True)
class UserEdit:
    compilation_key: str
    source_key: str
    source_number: str
    keep: bool
    """真: 用户确认或手动添加; 假: 用户去掉."""


@dataclass(frozen=True, slots=True)
class SoundResult:
    """一部合集与一部原片的声纹比过的结果. 两边都用番号的比对键."""

    compilation_key: str
    source_key: str
    spans: tuple[tuple[int, int, int], ...]
    matched: bool


@dataclass(frozen=True, slots=True)
class ReissuePair:
    """(fork) 系列清单里记成重发的一对, 两边都用番号的比对键."""

    later: str
    """清单里记成重发的那部."""
    earlier: str
    """它指向的原片."""


@dataclass(frozen=True, slots=True)
class Overlap:
    """(fork) 一部片的内容在另一部片里."""

    metadata_id: int
    """被标的一部."""
    other_id: int
    """包含它的一部 (重发对时是另一部)."""
    other_number: str
    presence: OverlapPresence
    relation: OverlapRelation
    basis: OverlapBasis
    unmatched_seconds: float | None = None
    longest_gap_seconds: float | None = None
    """中间最长的连续空档 (不含头尾)."""
    covered_ratio: float | None = None


@dataclass(frozen=True, slots=True)
class FormVerdict:
    metadata_id: int
    form: FilmForm
    file_seconds: float | None


@dataclass(frozen=True, slots=True)
class Coverage:
    """(fork) 一部片被声纹对上了多少."""

    film_seconds: float | None
    covered_seconds: float
    unmatched_seconds: float | None
    ratio: float | None


@dataclass(frozen=True, slots=True)
class Judgment:
    films: tuple[CompilationFilm, ...] = ()
    links: tuple[Link, ...] = ()
    overlaps: tuple[Overlap, ...] = ()
    forms: tuple[FormVerdict, ...] = ()


@dataclass(frozen=True, slots=True)
class LibraryFilm:
    id: int
    number: str
    title: str = ""
    """网站给的日文标题 (库里的标题可能译过)."""
    release: str | None = None
    runtime: int | None = None
    studio: str = ""
    series: str = ""
    actors: tuple[str, ...] = ()
    plots: tuple[str, ...] = ()
    file_seconds: float | None = None
    """(fork) 文件实测时长: 各分集最大文件之和; 任一分集没测到为空."""
    physical_confirmed: bool = False
    """(fork, A-16) javdb 与旧 NFO 之外有别家快照给了实体发售日, 才算有实体版: 只有 javdb 一家是单一来源; 旧 NFO 与库里的合并值
    (可能只来自旧 NFO) 不作证据."""
    content_type: ContentType | None = None


def summarize(metadata_id: int, kind: CompilationKind, links: Iterable[Link]) -> CompilationFilm:
    counted = [link for link in links if not is_tentative(link)]
    levels = [level for level in LinkLevel if any(link.level is level for link in counted)]
    return CompilationFilm(
        metadata_id=metadata_id,
        kind=kind,
        total=len(counted),
        in_library=sum(link.source_id is not None for link in counted),
        level=levels[0] if levels else None,
    )


def is_tentative(link: Link) -> bool:
    """不计入部数的: 可能的与用户去掉的."""
    return link.removed or link.level is LinkLevel.CANDIDATE
