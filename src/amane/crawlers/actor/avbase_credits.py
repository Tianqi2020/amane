"""(fork) avbase 作品表里的署名: 原创单体作品最新一部用的是哪个名字 (演员最新艺名的第一依据, 见 ``aggregate/latest_stage_name.py``).

合集 / 再版不算: 它们的署名跟着原片或当时的现名走, 日期却是新的. 原创 = 没有收录旧作 (``relworks.children`` 是它收录的作品,
``relworks.parents`` 是收录了它的合集, 后者不影响它自己)、出演者不超过 ``MAX_ORIGINAL_CAST`` 人、片名不带合集字样. 只署在一部原创作品上的名字 (素人企划的一次性化名) 不算艺名,
既不当现名也不当并用的对手 (``MIN_NAME_CREDITS``, 按不同的作品号计). 这里只看 avbase 一站; 署名要别的资料站也记着才采用,
由 ``aggregate/latest_stage_name.py`` 把关. 最新一部之前 ``AMBIGUOUS_DAYS`` 天内还有另一个名字的原创作品时
(两个名字并用) 不下结论. 只看演员页第 1 页 (站点按发售日从新到旧排, 每页 30 部), 不为此多翻页.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from ...utils.name_key import match_key

__all__ = [
    "AMBIGUOUS_DAYS",
    "MAX_ORIGINAL_CAST",
    "MIN_NAME_CREDITS",
    "REISSUE_DAYS",
    "LatestCredit",
    "is_compilation_title",
    "is_original_work",
    "latest_original_credit",
    "parallel_names",
]

MAX_ORIGINAL_CAST = 3
"""原创作品最多几位出演者: 合集动辄五人以上, 共演作品多在三人以内."""

MIN_NAME_CREDITS = 2
"""一个名字至少署在这么多部原创作品上才算艺名: 素人企划常给出演者起一次性的化名, avbase 照样归到本人名下.
刚改名、新名字只有一部的, 这里定不下, 交给下一条依据 (资料站主名)."""

REISSUE_DAYS = 90
"""收录的作品里最早的一部比它早这么多天以内的仍算原创: 同一作品拆开配信、素人系列凑成一张发行, 署名就是当时的."""

AMBIGUOUS_DAYS = 365
"""最新原创作品之前这么多天内另一个名字也有原创作品: 两个名字并用, 分不出哪个新."""

# 合集 / 总集编的片名字样; 「N時間」只认带数字的 (``4時間``), 片名里的「時間」一词不算.
_COMPILATION_TITLE = re.compile(
    r"ベスト|BEST|総集編|[0-9０-９]+\s*時間|福袋|コレクション|COLLECTION|傑作選|全集|名場面|作品集|セレクション|厳選|永久保存|再編集|[0-9０-９]+\s*枚組",
    re.IGNORECASE,
)
_MONTHS = {
    m: i for i, m in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)
}
# 「两个名字并用」的依据写法: 写 (``latest_original_credit``) 与读 (``parallel_names``) 共用, 库里旧快照也是这个写法.
_PARALLEL = "avbase 一年内「{newest}」与「{rivals}」都有原创作品, 两个名字并用"
_PARALLEL_BASIS = re.compile(r"^avbase 一年内「(?P<newest>.+?)」与「(?P<rivals>.+)」都有原创作品, 两个名字并用$")
# ``works[].min_date`` 是 JS 的 Date 字符串 (``Fri Mar 05 2027 09:00:00 GMT+0900 (...)``).
_JS_DATE = re.compile(r"^\w{3} (?P<month>\w{3}) (?P<day>\d{1,2}) (?P<year>\d{4})")


@dataclass(frozen=True)
class LatestCredit:
    """avbase 作品署名看出的现名. ``name`` 为空 = 看过作品但定不下, ``basis`` 写明原因."""

    name: str | None
    basis: str


def is_original_work(work: Mapping[str, object]) -> bool:
    """原创单体作品: 没有收录旧作、出演者不超过 ``MAX_ORIGINAL_CAST`` 人、片名不带合集字样."""
    if _collects_old_works(work):
        return False
    actors = work.get("actors")
    if not isinstance(actors, list) or not 0 < len(actors) <= MAX_ORIGINAL_CAST:
        return False
    title = work.get("title")
    return not is_compilation_title(title if isinstance(title, str) else None)


def _collects_old_works(work: Mapping[str, object]) -> bool:
    """收录的作品里有早于它 ``REISSUE_DAYS`` 天以上的; 收录了作品却看不出早多少 (两边有一方没有日期) 的也算."""
    relworks = work.get("relworks")
    children = relworks.get("children") if isinstance(relworks, Mapping) else None
    if not isinstance(children, list) or not children:
        return False
    released = _date(work.get("min_date"))
    dates = [d for child in children if isinstance(child, Mapping) and (d := _date(child.get("min_date"))) is not None]
    return released is None or not dates or (released - min(dates)).days > REISSUE_DAYS


def is_compilation_title(title: str | None) -> bool:
    """片名带合集 / 再版字样."""
    return title is not None and _COMPILATION_TITLE.search(title) is not None


def latest_original_credit(works: object, talent_id: object) -> LatestCredit | None:
    """avbase 演员页作品表 (``pageProps.works``) 里这位演员 (``talent.id``) 原创作品的最新署名; 作品没带出演者 (旧格式) 时 ``None``."""
    if not isinstance(works, list) or talent_id is None:
        return None
    wanted = str(talent_id)
    credits: list[tuple[date, str, str]] = []
    saw_cast = False
    for work in works:
        cast = work.get("actors") if isinstance(work, Mapping) else None
        if not isinstance(work, Mapping) or not isinstance(cast, list):
            continue
        saw_cast = True
        when = _date(work.get("min_date"))
        name = _credited_name(cast, wanted)
        if when is None or not name or not is_original_work(work):
            continue
        credits.append((when, name, str(work.get("work_id") or "").upper()))
    if not saw_cast:
        return None
    if not credits:
        return LatestCredit(None, "avbase 作品表第 1 页没有原创单体作品")
    # 按不同的作品计: 作品表里同一部作品有时列两次.
    uses = Counter(key for key, _ in {(match_key(name), number or when.isoformat()) for when, name, number in credits})
    credits = [c for c in credits if uses[match_key(c[1])] >= MIN_NAME_CREDITS]
    if not credits:
        return LatestCredit(None, f"avbase 作品表第 1 页没有署在 {MIN_NAME_CREDITS} 部以上原创单体作品上的名字")
    credits.sort(key=lambda c: c[0], reverse=True)
    newest, name, number = credits[0]
    rivals = {
        other
        for when, other, _ in credits[1:]
        if (newest - when).days <= AMBIGUOUS_DAYS and match_key(other) != match_key(name)
    }
    if rivals:
        return LatestCredit(None, _PARALLEL.format(newest=name, rivals="」「".join(sorted(rivals))))
    return LatestCredit(name, f"avbase 最新原创作品 {number} ({newest.isoformat()}) 的署名")


def parallel_names(basis: str | None) -> tuple[str, ...]:
    """依据写着「两个名字并用」时那几个名字, 最近一部署的排最前; 别的依据为空."""
    match = _PARALLEL_BASIS.match(basis or "")
    return (match["newest"], *match["rivals"].split("」「")) if match is not None else ()


def _credited_name(actors: Sequence[object], talent_id: str) -> str:
    for actor in actors:
        if not isinstance(actor, Mapping):
            continue
        talent = actor.get("talent")
        if isinstance(talent, Mapping) and str(talent.get("id")) == talent_id:
            name = actor.get("name")
            return name.strip() if isinstance(name, str) else ""
    return ""


def _date(value: object) -> date | None:
    match = _JS_DATE.match(value.strip()) if isinstance(value, str) else None
    if match is None or match["month"] not in _MONTHS:
        return None
    try:
        return date(int(match["year"]), _MONTHS[match["month"]], int(match["day"]))
    except ValueError:
        return None
