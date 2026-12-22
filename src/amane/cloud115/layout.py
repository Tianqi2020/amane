"""影片在 115 归档文件夹里的位置 (纯函数): ``/<归档文件夹>/<分组>/<系列名或番号前缀>/<番号>``.

分组登记在设置 ``cloud115.archive_groups``, 按顺序取第一个符合的; 都不符合的 (多半是片库里没有、也查不到属于哪个系列的) 放 ``unsorted_folder``.
位置只由条目的内容类型与系列决定, 不看本机文件放在哪个媒体库. 没核实过的片 (``scope.Scope.verified``) 另放 ``unverified_folder``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..organize.template import field_as_folder
from ..parsing import ContentType, infer_content_type
from .api import Cloud115GroupSplit, Cloud115SeriesRule
from .classify import number_prefix

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from ..config.manager import Cloud115Config
    from ..db.repos.cloud115 import LibraryFilm


@dataclass(frozen=True, slots=True)
class FilmFacts:
    """定归档位置要用的两件事."""

    in_library: bool = False
    content_type: ContentType | None = None
    """为空时按番号推断."""
    series: str | None = None
    """系列名; 空串 = 单集片, ``None`` = 不知道."""


UNKNOWN_FILM = FilmFacts()


def film_facts(films: Mapping[str, Sequence[LibraryFilm]], listed: Mapping[str, str | None]) -> dict[str, FilmFacts]:
    """番号比对键 → 归档依据. 片库条目优先; 片库里没有的看系列补全的作品清单 ``listed``.

    同号的几个条目系列或类型不一致时, 分不清文件是哪一部, 对应的那一项按不知道处理.
    """
    facts = {key: FilmFacts(series=series) for key, series in listed.items()}
    for key, members in films.items():
        types = {film.content_type for film in members}
        series = {film.series for film in members}
        facts[key] = FilmFacts(
            in_library=True,
            content_type=types.pop() if len(types) == 1 else None,
            series=series.pop() if len(series) == 1 else None,
        )
    return facts


@dataclass(frozen=True, slots=True)
class _Group:
    folders: tuple[str, ...]
    types: frozenset[ContentType]
    series: Cloud115SeriesRule
    split_by: Cloud115GroupSplit


@dataclass(frozen=True, slots=True)
class ArchiveLayout:
    root: str
    unsorted: str
    unverified: str
    groups: tuple[_Group, ...]

    @classmethod
    def from_config(cls, cfg: Cloud115Config) -> ArchiveLayout:
        return cls(
            root=cfg.archive_root,
            unsorted=cfg.unsorted_folder,
            unverified=cfg.unverified_folder,
            groups=tuple(
                _Group(tuple(g.folder.split("/")), frozenset(g.types), g.series, g.split_by) for g in cfg.archive_groups
            ),
        )

    def folders(self, number: str, facts: FilmFacts) -> tuple[str, ...]:
        """这部片的文件夹, 从归档文件夹到番号逐级列出."""
        # 系列名里只有不能作文件夹名的字符时, 按不知道系列处理.
        series = field_as_folder(facts.series) or None if facts.series else facts.series
        film = number.upper()
        content_type = facts.content_type or infer_content_type(number)
        for group in self.groups:
            if group.types and content_type not in group.types:
                continue
            if group.series is Cloud115SeriesRule.SERIES and not series:
                continue
            if group.series is Cloud115SeriesRule.SINGLE and series != "":
                continue
            match group.split_by:
                case Cloud115GroupSplit.SERIES:
                    middle = (series,) if series else ()
                case Cloud115GroupSplit.PREFIX:
                    middle = (number_prefix(number),)
                case Cloud115GroupSplit.NONE:
                    middle = ()
            return (self.root, *group.folders, *middle, film)
        return (self.root, self.unsorted, number_prefix(number), film)

    def unverified_folders(self, number: str) -> tuple[str, ...]:
        """没核实过的片: 不按系列分, 免得和核实过的混在一起."""
        return (self.root, self.unverified, number_prefix(number), number.upper())
