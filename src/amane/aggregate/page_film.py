"""(fork) Q270: 演员资料页列本片的那一条是不是本片 (纯函数, 用户 12-27 定的判法; 番号会被别家重复用).

保留只凭下面之一:

1. 页面上这条的日期等于任何一个影片来源写的本片发售日 (各站写法不同、差一两天的, 只要等于某一个来源写的就算);
   页面条目的发行日与片名都和本片一致 (``same_work``) 的照旧算;
2. 日期对不上或页面没有日期时, 两条都对上: 本片发售日在她其它作品最早到最晚之间, 且本片片商在她其它作品的片商里出现过;
   同时她不是名单上已有的人换了名字.

其余不自动撤下, 也不自动补, 进待审并写明依据, 由用户定. 生日不参与.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass

from ..crawlers.parsing import fold_studio


@dataclass(frozen=True)
class PageFilmFacts:
    """本片的发售日、片商与各来源写的日期."""

    release: str = ""
    studio: str = ""
    dates: tuple[tuple[str, str], ...] = ()
    """(来源键, ``YYYY-MM-DD``)."""


def judge_page_film(
    film: PageFilmFacts,
    *,
    page_dates: Collection[str],
    same_work: bool,
    works_from: str,
    works_to: str,
    works_studios: Collection[str],
    renamed: Collection[str],
) -> tuple[bool, str]:
    """(能不能认这一条是本片, 依据). ``works_studios`` 是她其它作品片商的全部写法."""
    known: dict[str, list[str]] = {}
    for key, day in film.dates:
        if key not in (sources := known.setdefault(day[:10], [])):
            sources.append(key)
    if film.release:
        known.setdefault(film.release[:10], [])
    days = sorted({day[:10] for day in page_dates if day})
    matched = [day for day in days if day in known]
    in_span = bool(film.release and works_from and works_from <= film.release[:10] <= works_to)
    studio = fold_studio(film.studio)
    same_studio = bool(studio) and studio in {fold_studio(name) for name in works_studios}
    by_date = bool(matched) or same_work
    by_career = in_span and same_studio and not renamed

    page = f"演员页条目日期 {'、'.join(days) if days else '没有'}"
    listed = "; ".join(f"{day} ({'、'.join(keys)})" if keys else day for day, keys in sorted(known.items())) or "没有"
    span = f"{works_from}～{works_to}" if works_from else "没有"
    evidence = "; ".join(
        (
            page + (" (等于来源写的日期)" if matched else ""),
            f"各来源发售日 {listed}",
            f"她其它作品 {span}, 本片发售日{'在其中' if in_span else '不在其中'}",
            f"片商 {film.studio or '不明'} {'出现过' if same_studio else '没出现过'}",
            f"另名重合: {'、'.join(sorted(renamed)) if renamed else '没有'}",
        )
    )
    return by_date or by_career, evidence
