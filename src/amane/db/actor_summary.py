"""(fork) 没有简介的演员: 由程序按库里的资料与作品整理一段说明.

多数演员没有维基词条, 别的站也没有写她的文字; 但生日、出身、作品、片商每位都有. 这段文字**只在读取时生成**, 不写入
``Actor.overview`` (那里只存站点原文或用户手写的文字, 见 ``db/actor_overview.py``), 有了简介就不再生成; 界面标明是整理的.

只用中文撰写, 简介的目标语言不是中文时不生成.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..enums import ActorGender, Language, MetadataField
from ..utils.dates import date_precision
from ..utils.language import has_han
from ..utils.name_key import match_key

if TYPE_CHECKING:
    from ..config import HotSettings
    from .models import Actor

_LANGUAGES = frozenset({Language.ZH_CN, Language.ZH_TW})
MAX_STUDIOS = 3
MAX_NAMES = 4

_ROLE = {ActorGender.FEMALE: "AV 女优", ActorGender.MALE: "AV 男优"}


@dataclass(frozen=True)
class LibraryWorks:
    """库里这位演员的作品."""

    count: int = 0
    first: str | None = None
    last: str | None = None
    studios: tuple[str, ...] = ()
    """片商, 作品多的在前."""


def writes_summary(hot: HotSettings) -> bool:
    """简介的目标语言是中文 (或没有设置目标语言) 时才整理."""
    target = hot.scraping.field_language.get(MetadataField.PLOT)
    return target is None or target in _LANGUAGES


def spoken_date(value: str | None) -> str | None:
    """``1990-01-02`` → ``1990 年 1 月 2 日``; 只知道年份 / 年月的写到知道的那一级."""
    precision = date_precision(value)
    if value is None or precision is None:
        return None
    year, *rest = value.strip().split("-")
    text = f"{int(year)} 年"
    if precision in ("month", "day"):
        text += f" {int(rest[0])} 月"
    if precision == "day":
        text += f" {int(rest[1])} 日"
    return text


def _spoken_month(value: str | None) -> str | None:
    return spoken_date(f"{value[:7]}-00") if value else None


def first_listed_work(raw: Mapping[str, Any] | None, accepted: Collection[str]) -> str | None:
    """采用的站列全了的作品表里最早的发售日; 作品表没列全的站 (只看了前几页) 说明不了哪部最早."""
    days = [
        str(day)[:10]
        for site in accepted
        if isinstance(page := (raw or {}).get(site), Mapping)
        and page.get("films_complete") is True
        and (day := page.get("films_oldest"))
    ]
    return min((day for day in days if date_precision(day) == "day"), default=None)


def compose_summary(
    actor: Actor, *, works: LibraryWorks, first_listed: str | None = None, aliases: Sequence[str] = ()
) -> str | None:
    """整理出的一段说明; 作品的日期与片商都不知道时为 ``None`` (只剩生日与作品数, 页面上已经有)."""
    if first_listed is None and works.first is None and not works.studios:
        return None
    sentences: list[str] = []
    profile = [
        _ROLE.get(actor.gender, "影片演员"),
        f"{born}出生" if (born := spoken_date(actor.birthday)) else None,
        f"出生地为{_spaced(actor.birthplace.strip())}" if actor.birthplace and actor.birthplace.strip() else None,
    ]
    known = [part for part in profile if part]
    if len(known) > 1:
        sentences.append("，".join(known))
    if first_listed and (works.first is None or first_listed < works.first):
        sentences.append(f"资料站列出的最早作品发售于 {_spoken_month(first_listed)}")
    if works.count:
        sentences.append(_library_sentence(works))
    if names := _other_names(actor.name, aliases):
        more = f"等 {len(names)} 个" if len(names) > MAX_NAMES else ""
        sentences.append(f"其他艺名：{'、'.join(names[:MAX_NAMES])}{more}")
    return "".join(f"{sentence}。" for sentence in sentences)


def _spaced(text: str) -> str:
    """接在汉字后面: 拉丁字母与数字开头的前面空一格."""
    return f" {text}" if text[:1].isascii() else text


def _library_sentence(works: LibraryWorks) -> str:
    text = f"片库收录 {works.count} 部作品"
    first, last = _spoken_month(works.first), _spoken_month(works.last)
    if first and last:
        text += f"，发售于 {first}" if first == last else f"，发售于 {first}至 {last}"
    if works.studios:
        text += f"，{'片商为' if works.count == 1 else '主要片商为'}{_spaced('、'.join(works.studios[:MAX_STUDIOS]))}"
    return text


def _other_names(name: str, aliases: Sequence[str]) -> list[str]:
    """别名里的艺名: 假名与罗马字多为读音, 只差字形的写法是同一个名字, 都不列."""
    seen = {match_key(name)}
    out: list[str] = []
    for alias in aliases:
        key = match_key(alias)
        if has_han(alias) and key not in seen:
            seen.add(key)
            out.append(alias)
    return out
