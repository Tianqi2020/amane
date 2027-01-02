"""影片在 115 归档文件夹里的位置 (纯函数): ``/<归档文件夹>/<分组>/<系列名、番号前缀或卖家>/<番号>``. 番号文件夹里再按版本分, 见 ``versions``.

分组登记在设置 ``cloud115.archive_groups``, 按顺序取第一个符合的; 都不符合的 (多半是片库里没有、也查不到属于哪个系列的) 放 ``unsorted_folder``.
位置只由条目的内容类型、2D / VR 与系列决定, 不看本机文件放在哪个媒体库. 没核实过的片 (``scope.Scope.verified``) 另放 ``unverified_folder``.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING

from ..crawlers.series_facets import WorkFormat
from ..organize.template import field_as_folder
from ..parsing import ContentType, infer_content_type
from .api import Cloud115GroupSplit, Cloud115SeriesRule
from .classify import number_prefix
from .versions import UNKNOWN_SELLER

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from ..config.manager import Cloud115Config
    from ..db.repos.cloud115 import LibraryFilm, ListedWork


@dataclass(frozen=True, slots=True)
class FilmFacts:
    """定归档位置要用的事."""

    in_library: bool = False
    content_type: ContentType | None = None
    """为空时按番号推断."""
    series: str | None = None
    """系列名; 空串 = 单集片, ``None`` = 不知道."""
    form: WorkFormat | None = None
    """2D 还是 VR; ``None`` = 不知道 (番号看不出来, 见 ``parsing.is_vr``)."""
    seller: str | None = None
    """FC2 卖家."""
    compilation: bool | None = False
    """要单独放的总集编; ``None`` = 不知道."""
    discard: bool | None = False
    """内容已在库的可弃置候选; ``None`` = 不知道."""


UNKNOWN_FILM = FilmFacts()


def film_facts(
    films: Mapping[str, Sequence[LibraryFilm]],
    vr_films: Collection[int],
    listed: Mapping[str, ListedWork],
    compilations: Collection[int] = (),
    discards: Collection[int] = (),
) -> dict[str, FilmFacts]:
    """番号比对键 → 归档依据. 片库条目优先; ``vr_films``、``compilations`` 与 ``discards`` 是其中 VR 片、总集编与可弃置候选的条目 id.
    片库里没有的看系列补全的作品清单 ``listed``.

    同号的几个条目在某一项上不一致时, 分不清文件是哪一部, 对应的那一项按不知道处理.
    """
    facts = {
        key: FilmFacts(series=work.series, form=work.form, compilation=work.compilation) for key, work in listed.items()
    }
    for key, members in films.items():
        types = {film.content_type for film in members}
        series = {film.series for film in members}
        forms = {WorkFormat.VR if film.metadata_id in vr_films else WorkFormat.FLAT for film in members}
        apart = {film.metadata_id in compilations for film in members}
        aside = {film.metadata_id in discards for film in members}
        sellers = {film.studio for film in members if film.content_type is ContentType.FC2 and film.studio}
        facts[key] = FilmFacts(
            in_library=True,
            content_type=types.pop() if len(types) == 1 else None,
            series=series.pop() if len(series) == 1 else None,
            form=forms.pop() if len(forms) == 1 else None,
            seller=sellers.pop() if len(sellers) == 1 else None,
            compilation=apart.pop() if len(apart) == 1 else None,
            discard=aside.pop() if len(aside) == 1 else None,
        )
    return facts


@lru_cache(maxsize=65536)
def _content_type(number: str) -> ContentType:
    return infer_content_type(number)


@dataclass(frozen=True, slots=True)
class _Group:
    folders: tuple[str, ...]
    types: frozenset[ContentType]
    formats: frozenset[WorkFormat]
    series: Cloud115SeriesRule
    compilation: bool
    discard: bool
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
                _Group(
                    folders=tuple(g.folder.split("/")),
                    types=frozenset(g.types),
                    formats=frozenset(g.formats),
                    series=g.series,
                    compilation=g.compilation,
                    discard=g.discard,
                    split_by=g.split_by,
                )
                for g in cfg.archive_groups
            ),
        )

    def folders(self, number: str, facts: FilmFacts, seller: str | None = None) -> tuple[str, ...]:
        """这部片的文件夹, 从归档文件夹到番号逐级列出. ``seller`` 是原来的文件夹名写的 FC2 卖家, 没有时用片库里的."""
        # 系列名里只有不能作文件夹名的字符时, 按不知道系列处理.
        series = field_as_folder(facts.series) or None if facts.series else facts.series
        film = number.upper()
        content_type = facts.content_type or _content_type(number)
        for group in self.groups:
            if group.discard and not facts.discard:
                continue
            if group.compilation and facts.compilation is None:
                break
            if group.compilation and not facts.compilation:
                continue
            if group.types and content_type not in group.types:
                continue
            if group.formats and facts.form not in group.formats:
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
                case Cloud115GroupSplit.SELLER:
                    middle = (_seller_folder(seller, facts),)
                case Cloud115GroupSplit.NONE:
                    middle = ()
            return (self.root, *group.folders, *middle, film)
        return (self.root, self.unsorted, number_prefix(number), film)

    def unverified_folders(self, number: str, facts: FilmFacts, seller: str | None = None) -> tuple[str, ...]:
        """没核实过的片: 不按系列分, 免得和核实过的混在一起."""
        middle = (number_prefix(number),)
        if (facts.content_type or _content_type(number)) is ContentType.FC2:
            middle = (*middle, _seller_folder(seller, facts))
        return (self.root, self.unverified, *middle, number.upper())


def _seller_folder(seller: str | None, facts: FilmFacts) -> str:
    return field_as_folder(seller or facts.seller or "") or UNKNOWN_SELLER
