"""(fork) avbase 作品表里的署名: 原创单体作品最新一部用的是哪个名字 (演员最新艺名的第一依据, 见 ``aggregate/latest_stage_name.py``).

合集 / 再版不算: 它们的署名跟着原片或当时的现名走, 日期却是新的. 原创 = 没有收录旧作 (``relworks.children`` 是它收录的作品)、
不是从更早的作品里切出来的 (``relworks.parents`` 是收录了它的作品: 都比它晚发售才是原片后来被收进合集)、出演者不超过 ``MAX_ORIGINAL_CAST`` 人、片名不带合集字样. 只署在一部原创作品上的名字 (素人企划的一次性化名) 不算艺名,
既不当现名也不当并用的对手 (``MIN_NAME_CREDITS``, 按不同的作品号计). 这里只看 avbase 一站; 署名要别的资料站也记着才采用,
由 ``aggregate/latest_stage_name.py`` 把关. 下列情形不下结论: 最新一部之前 ``AMBIGUOUS_DAYS`` 天内还有另一个名字的原创作品
(两个名字并用); 她另有别的名字, 而这个名字连同合集在内只出现在一个厂牌的番号上 (厂牌给的化名); 有更晚的作品署着别的名字,
只因关系日期查不到而认不出是不是原创. 只看演员页第 1 页 (站点按发售日从新到旧排, 每页 30 部), 不为此多翻页.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date

from ...utils.name_key import match_key
from ..number_routing import number_prefix

__all__ = [
    "AMBIGUOUS_DAYS",
    "MAX_ORIGINAL_CAST",
    "MIN_NAME_CREDITS",
    "REISSUE_DAYS",
    "LatestCredit",
    "WorkRecord",
    "is_compilation_title",
    "is_original_work",
    "is_solo_work",
    "label_alias",
    "latest_original_credit",
    "parallel_names",
    "release_dates",
    "work_records",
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
# 厂牌化名的依据写法: 写与读 (``label_alias``) 共用.
_LABEL_ALIAS = "avbase 署名「{name}」只出现在 {label} 一个厂牌的番号上, 可能是厂牌给的化名"
_LABEL_ALIAS_BASIS = re.compile(r"^avbase 署名「(?P<name>.+)」只出现在 \S+ 一个厂牌的番号上, 可能是厂牌给的化名$")
_PART_SUFFIX = re.compile(r"(?:\d{2}|[A-Z])$")
# ``works[].min_date`` 是 JS 的 Date 字符串 (``Fri Mar 05 2027 09:00:00 GMT+0900 (...)``).
_JS_DATE = re.compile(r"^\w{3} (?P<month>\w{3}) (?P<day>\d{1,2}) (?P<year>\d{4})")


@dataclass(frozen=True)
class LatestCredit:
    """avbase 作品署名看出的现名. ``name`` 为空 = 看过作品但定不下, ``basis`` 写明原因."""

    name: str | None
    basis: str
    credited: Mapping[str, str] = field(default_factory=dict)
    """作品表里的每个署名 -> 没被认作合集 / 再版的作品里最近一部的日期 (``YYYY-MM-DD``); 只在合集 / 再版上署过的为空串."""
    originals: Mapping[str, list[list[str]]] = field(default_factory=dict)
    """每个署名 -> 它的原创作品 ``[日期, 片商, 作品号]``, 按日期、作品号排; 只收认得准是原创的 (``_originality`` 为 ``True``).
    一部作品一项 (``_one_per_work``)."""
    solo: Mapping[str, list[list[str]]] = field(default_factory=dict)
    """每个署名 -> 它的单人作品 ``[日期, 作品号, 收录它的作品号...]``, 按日期排 (``is_solo_work``).
    收录它的作品发售日在本页查不到时作品号照记, 读的一方拿库里影片的发售日再认 (``latest_stage_name.name_usage``)."""


@dataclass(frozen=True)
class WorkRecord:
    """一部作品认再版要用的几项 (``aggregate/reissue_works.py``); ``parents`` / ``children``: 收录它的 / 它收录的作品 ``(作品号, 发售日)``."""

    number: str
    released: date | None = None
    title: str = ""
    maker: str = ""
    parents: tuple[tuple[str, date | None], ...] = ()
    children: tuple[tuple[str, date | None], ...] = ()

    def merged(self, other: WorkRecord) -> WorkRecord:
        """同一作品号的两份记录: 日期取较早的, 空的项用另一份补, 收录关系取并集."""
        days = [d for d in (self.released, other.released) if d is not None]
        return WorkRecord(
            self.number,
            min(days) if days else None,
            self.title or other.title,
            self.maker or other.maker,
            tuple(dict.fromkeys((*self.parents, *other.parents))),
            tuple(dict.fromkeys((*self.children, *other.children))),
        )


def work_records(works: object) -> list[WorkRecord]:
    """avbase 演员页作品表里的作品, 连同关系里带着作品号的条目."""
    found: list[WorkRecord] = []
    for work in works if isinstance(works, list) else []:
        if not isinstance(work, Mapping) or not (number := _number(work)):
            continue
        title = work.get("title")
        related = [
            tuple((n, _date(w.get("min_date"))) for w in _related(work, side) if (n := _number(w)))
            for side in ("parents", "children")
        ]
        found.append(
            WorkRecord(
                number,
                _date(work.get("min_date")),
                title if isinstance(title, str) else "",
                _maker(work),
                related[0],
                related[1],
            )
        )
        found.extend(
            WorkRecord(n, _date(w.get("min_date")), t if isinstance(t := w.get("title"), str) else "", _maker(w))
            for side in ("parents", "children")
            for w in _related(work, side)
            if (n := _number(w)) and (w.get("min_date") or w.get("title"))
        )
    return found


def is_solo_work(work: Mapping[str, object], released: Mapping[str, date] | None = None) -> bool:
    """单人作品: 出演者只有一人, 片名不带合集字样, 不是认得出的旧作再版 / 从更早作品里切出来的. 素人作品也算; 收录关系查不到日期、
    认不出是不是再版的也算."""
    actors, title = work.get("actors"), work.get("title")
    if not isinstance(actors, list) or len(actors) != 1:
        return False
    if is_compilation_title(title if isinstance(title, str) else None):
        return False
    lookup = released or {}
    if _collects_old_works(work, lookup) is True:
        return False
    when = _date(work.get("min_date"))
    # 同一天的收录关系不算切出来的 (``reissue_works``: 记作查不到)
    return when is None or not any(
        (day := _released_on(p, lookup)) is not None and day < when for p in _related(work, "parents")
    )


def is_original_work(work: Mapping[str, object], released: Mapping[str, date] | None = None) -> bool:
    """原创单体作品: 没有收录旧作、不是切出来的、出演者不超过 ``MAX_ORIGINAL_CAST`` 人、片名不带合集字样. ``released`` 见 ``release_dates``."""
    return _originality(work, released or {}) is True


def _originality(work: Mapping[str, object], released: Mapping[str, date]) -> bool | None:
    """是不是原创单体作品; 只因收录它 / 它收录的作品查不到日期而认不出时 ``None``."""
    actors, title = work.get("actors"), work.get("title")
    if not isinstance(actors, list) or not 0 < len(actors) <= MAX_ORIGINAL_CAST:
        return False
    if is_compilation_title(title if isinstance(title, str) else None):
        return False
    derived = (_collects_old_works(work, released), _cut_from_another(work, released))
    if True in derived:
        return False
    return None if None in derived else True


def release_dates(works: Sequence[object]) -> dict[str, date]:
    """作品表里 作品号 -> 发售日: 演员页的 ``relworks`` 各项只有作品号, 日期要到同一张表里查."""
    return {
        number: when
        for work in works
        if isinstance(work, Mapping) and (number := _number(work)) and (when := _date(work.get("min_date"))) is not None
    }


def _collects_old_works(work: Mapping[str, object], released: Mapping[str, date]) -> bool | None:
    """收录的作品里有早于它 ``REISSUE_DAYS`` 天以上的; 收录了作品却查不到早多少时 ``None`` (它自己拆开的分段除外)."""
    children = _related(work, "children")
    if not children:
        return False
    number, when = _number(work), _date(work.get("min_date"))
    if when is None:
        return True
    dates = [
        _released_on(c, released) for c in children if _released_on(c, released) or not _is_part(_number(c), number)
    ]
    if any(d is not None and (when - d).days > REISSUE_DAYS for d in dates):
        return True
    return None if None in dates else False


def _cut_from_another(work: Mapping[str, object], released: Mapping[str, date]) -> bool | None:
    """收录了它的作品里有不比它晚发售的: 是从那部里切出来重新发行的, 署名是那部当时的.

    收录它的作品查不到日期时 ``None``: 可能是更早的作品, 也可能是没挂在她名下的更晚的合集."""
    parents = _related(work, "parents")
    if not parents:
        return False
    when = _date(work.get("min_date"))
    dates = [_released_on(p, released) for p in parents]
    if when is None or any(d is not None and d <= when for d in dates):
        return True
    return None if None in dates else False


def _released_on(work: Mapping[str, object], released: Mapping[str, date]) -> date | None:
    return _date(work.get("min_date")) or released.get(_number(work))


def _related(work: Mapping[str, object], side: str) -> list[Mapping[str, object]]:
    relworks = work.get("relworks")
    listed = relworks.get(side) if isinstance(relworks, Mapping) else None
    return [w for w in listed if isinstance(w, Mapping)] if isinstance(listed, list) else []


def _maker(work: Mapping[str, object]) -> str:
    """作品的片商 (``products[].maker.name``); ``厂牌/母厂`` 取母厂, 没写的为空串."""
    products = work.get("products")
    for product in products if isinstance(products, list) else []:
        maker = product.get("maker") if isinstance(product, Mapping) else None
        name = maker.get("name") if isinstance(maker, Mapping) else None
        if isinstance(name, str) and name.strip():
            return re.split(r"[/／]", name.strip())[-1].strip()
    return ""


def _number(work: Mapping[str, object]) -> str:
    return str(work.get("work_id") or "").upper()


def _is_part(number: str, whole: str) -> bool:
    """``number`` 是 ``whole`` 拆开发行的一段: 作品号后面多两位数字或一个字母."""
    return bool(whole) and number.startswith(whole) and _PART_SUFFIX.match(number, len(whole)) is not None


def _whole_number(work: Mapping[str, object]) -> str:
    """分段记成完整版的作品号, 几段只算一部作品; 其余是自己的作品号."""
    number = _number(work)
    return next((w for p in _related(work, "parents") if _is_part(number, w := _number(p))), number)


def is_compilation_title(title: str | None) -> bool:
    """片名带合集 / 再版字样."""
    return title is not None and _COMPILATION_TITLE.search(title) is not None


def latest_original_credit(works: object, talent_id: object) -> LatestCredit | None:
    """avbase 演员页作品表 (``pageProps.works``) 里这位演员 (``talent.id``) 原创作品的最新署名; 作品没带出演者 (旧格式) 时 ``None``."""
    if not isinstance(works, list) or talent_id is None:
        return None
    wanted = str(talent_id)
    credits: list[tuple[date, str, str]] = []
    unsettled: list[tuple[date, str, str]] = []
    released = release_dates(works)
    whole: dict[str, str] = {}
    credited: dict[str, str] = {}
    originals: defaultdict[str, defaultdict[str, list[_Listing]]] = defaultdict(lambda: defaultdict(list))
    labels: defaultdict[str, set[str]] = defaultdict(set)
    saw_cast = False
    solo: defaultdict[str, set[tuple[str, ...]]] = defaultdict(set)
    for work in works:
        cast = work.get("actors") if isinstance(work, Mapping) else None
        if not isinstance(work, Mapping) or not isinstance(cast, list):
            continue
        saw_cast = True
        when = _date(work.get("min_date"))
        name = _credited_name(cast, wanted)
        original = _originality(work, released)
        if when is None or not name:
            continue
        number = _number(work)
        if is_solo_work(work, released):
            unit = _whole_number(work)
            sources = {_number(p) for p in _related(work, "parents")} - {"", number, unit}
            solo[name].add((when.isoformat(), unit, *sorted(sources)))
        labels[match_key(name)].add(number_prefix(number) or number)
        credited[name] = max(credited.get(name, ""), "" if original is False else when.isoformat())
        if original is False:
            continue
        if original is None:
            unsettled.append((when, name, number))
            continue
        credits.append((when, name, number))
        whole[number] = unit = _whole_number(work)
        maker = _maker(work)
        originals[name][unit or when.isoformat()].append((number != unit, not maker, when.isoformat(), unit, maker))
    if not saw_cast:
        return None
    name, basis = _newest_name(credits, unsettled, whole, labels)
    return LatestCredit(
        name,
        basis,
        credited,
        {n: _one_per_work(originals[n]) for n in sorted(originals)},
        {n: [list(item) for item in sorted(solo[n])] for n in sorted(solo)},
    )


_Listing = tuple[bool, bool, str, str, str]
"""作品表里一部原创的一项: (是分段, 没写片商, 日期, 完整版的作品号, 片商)."""


def _one_per_work(works: Mapping[str, Sequence[_Listing]]) -> list[list[str]]:
    """分段、重复列出 (片商写法可能不同) 的同一部作品只留一项, 这部作品就只算一家片商: 先取完整版那一项, 再取写了片商的, 再取日期最早、
    片商名排最前的. 结果按日期、作品号排, 与作品表的次序无关."""
    picked = (min(listed) for listed in works.values())
    return sorted(([day, maker, number] for _, _, day, number, maker in picked), key=lambda w: (w[0], w[2], w[1]))


def _newest_name(
    credits: list[tuple[date, str, str]],
    unsettled: Sequence[tuple[date, str, str]],
    whole: Mapping[str, str],
    labels: Mapping[str, Collection[str]],
) -> tuple[str | None, str]:
    """最新艺名与依据; 定不下时名字为 ``None``. ``credits`` / ``unsettled``: 原创的 / 认不出是不是原创的作品 (日期, 署名, 作品号);
    ``whole``: 作品号 -> 完整版的作品号; ``labels``: 署名 -> 全部作品 (含合集) 的番号字头."""
    if not credits:
        return None, "avbase 作品表第 1 页没有原创单体作品"
    # 按不同的作品计: 作品表里同一部作品有时列两次, 也有拆成几段各列一次的.
    uses = Counter(
        key for key, _ in {(match_key(name), whole[number] or when.isoformat()) for when, name, number in credits}
    )
    names = {match_key(name) for _, name, _ in (*credits, *unsettled)}
    credits = [c for c in credits if uses[match_key(c[1])] >= MIN_NAME_CREDITS]
    if not credits:
        return None, f"avbase 作品表第 1 页没有署在 {MIN_NAME_CREDITS} 部以上原创单体作品上的名字"
    credits.sort(key=lambda c: c[0], reverse=True)
    newest, name, number = credits[0]
    rivals = {
        other
        for when, other, _ in credits[1:]
        if (newest - when).days <= AMBIGUOUS_DAYS and match_key(other) != match_key(name)
    }
    if rivals:
        return None, _PARALLEL.format(newest=name, rivals="」「".join(sorted(rivals)))
    key = match_key(name)
    if len(labels[key]) == 1 and len(names) > 1:
        return None, _LABEL_ALIAS.format(name=name, label=next(iter(labels[key])))
    later = max((u for u in unsettled if u[0] > newest and match_key(u[1]) != key), default=None)
    if later is not None:
        return None, f"avbase 更晚的 {later[2]} ({later[0].isoformat()}) 署名「{later[1]}」, 认不出是不是原创作品"
    return name, f"avbase 最新原创作品 {number} ({newest.isoformat()}) 的署名"


def parallel_names(basis: str | None) -> tuple[str, ...]:
    """依据写着「两个名字并用」时那几个名字, 最近一部署的排最前; 别的依据为空."""
    match = _PARALLEL_BASIS.match(basis or "")
    return (match["newest"], *match["rivals"].split("」「")) if match is not None else ()


def label_alias(basis: str | None) -> str:
    """依据写着「只出现在一个厂牌的番号上」时那个名字; 别的依据为空."""
    match = _LABEL_ALIAS_BASIS.match(basis or "")
    return match["name"] if match is not None else ""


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
