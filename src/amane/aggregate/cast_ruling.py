"""(fork) 出演名单与共演待审的收尾裁定 (纯函数, 不读库): 收、不收、待审都从 ``rule_cast`` 出, 结论带依据.

在主合并、共演补充之后跑一次, 拿全部网上来源 (旧 NFO 不算) 重新核对名单与共演记录.

**别的组没列她、几个非官方组名单完全相同但没有她、她的资料页作品表里没有这部片, 都不是反证** (取舍原则: 人是真的、没有硬依据就收,
DMM / MGS 只列一部分而素人百科更全时取百科). **不收或去掉一位只凭下面之一**, 依据记在 ``reason``:

1. ``official_complete``: 官方名单完整且人数对上 (片名写明的人数; 「单体作品」分类只说明主演一位, 配角照样有, 不算人数), 里面没有她;
2. ``mirror_only``: 有官方名单, 只有 javbus 列了她, 素人百科有这部片而没列她, avwiki 或 avbase 也有这部片而没列她, 且不是总集编
   (素人百科没取到这部片、或是总集编: 不去掉, 记 ``mirror_unchecked`` 待审). 名单上没有她、javbus 的名单人数与各来源一致写的
   那批人相同而正好把其中一位换成了她 (位置有主, ``_mirror_seat``) 时不用等素人百科, 同样结案;
3. ``same_person`` / ``replaced_by_full_name``: 查明这个署名是另一位 (写法不同、旧名、官方只写名而名单已换全名);
4. ``unverified_credit``: 官方署名是占位 / 角色名 (纯罗马字、只写名、「素人」「○○さん」) 查无其人而别的站给出真人. 署名是完整姓名的, 要两组以上
   写法一致地写成另一位才换; 否则署名保留, 别的写法进待审.

用户采纳过的、带变性者标记的不动; 只有 JavLibrary 列的维持 ``reference_only`` 待审 (演员库确认过且她别的作品独立来源也署她的按单一来源判, ``rescue.judge_costar``, Q563). 结案是把共演记录记成 ``withdrawn``, 不删行, 可在待审里
采纳翻案; 来源没变重刮不再挂待审. 影片来源都没列、演员页作品表有本片的人, 没有反证就补进名单 (``actor_pages``, 一个页面也算; 只写名的先待审; 补完超过片名人数的
全部记 ``count_mismatch`` 待审). 页面上这条认不认得是本片看日期、时期和片商 (``aggregate/page_film.py``); 认不得的不自动补 (``page_unmatched``),
认不出页面那条是本片的、有反证或发行早于出道的, 库里名单上有她也撤下记待审 (``page_unmatched_listed``, Q517、Q567). 自动补还要: 那一页的身份记录核对过 (``accepted`` 且 ``confirmed``, 否则 ``page_unverified``), 且没有反证
(``aggregate/cast_counter.py``, 否则 ``page_counter``). 条目点到了名单上的人、却漏了名单上多源一致的人又另列了影片来源和本人资料页都没有本片的人,
也算反证 (``_entry_mismatch``, Q324; 条目写了「ほか」也一样), 以前这样补进的拿下待审. 官方只写名换成全名时, 全名只有 javbus 写着、资料页也没有的不结案.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from itertools import combinations
from typing import Any

from ..crawlers.models import FilmActor
from ..enums import ActorGender
from ..parsing.actor_name import split_actor_aliases
from ..utils.name_key import match_key
from ..utils.name_variants import romaji_keys
from .actor_identity import source_group
from .actor_merge import (
    NON_INDEPENDENT_SITES,
    OFFICIAL_ACTOR_SITES,
    ActorEntity,
    _has_simplified_only_char,
    costar_matcher,
    is_role_name,
    site_group,
)
from .cast_counter import MIN_NAME_PART, may_be_same_name
from .given_name import is_given_name
from .page_film import PageFilmFacts, judge_page_film
from .rescue import REFERENCE_ONLY_GROUPS
from .tunables import actor_settings

_WIKI_GROUP = "sougouwiki_film"
"""DMM 只列一部分时按它 (用户 12-20): 它比一致的那批人多时, 那批人不算完整."""
_CORROBORATORS = ("avwiki", "avbase")

__all__ = ["CastRuling", "PagePerson", "declared_total", "rule_cast", "writing_key"]

MIRROR_GROUPS = frozenset({"javbus"})
"""名单抄自 DMM 的站点组: 与 DMM 一致说明不了名单完整."""

_HIRAGANA_SHIFT = str.maketrans({chr(c): chr(c - 0x60) for c in range(0x30A1, 0x30F7)})
_TOTAL_IN = re.compile(r"(?:ほか|他)\s*計\s*([0-9０-９]+)\s*[名人]")
_MORE_IN = re.compile(r"(?:ほか|他)\s*([0-9０-９]+)\s*[名人]")
_PARTIAL_IN = re.compile(r"ほか\s*$|他多数\s*$")
_MENTION_BREAK = re.compile(r"[:,/()\[\]【】「」『』&×;。、→⇒~〜|+■*]+")  # NFKC 之后: 全角标点已是半角
_WORD_BREAK = re.compile(r"[\s・·]+")
_HONORIFIC = re.compile(r"(?:ほか|他|さん|ちゃん)+$")


def off_era(entity: ActorEntity | None, release: str | None) -> bool:
    """演员库里有这个人 (唯一命中), 本片发行日比她已知最早作品早 ``actor_scraping.off_era_before_days`` 天以上, 或比已知最晚作品晚
    ``off_era_after_days`` 天以上 (中间没有已知作品; 门槛是我们定的). 已知日期见 ``get_actor_work_spans``; 缺日期不判."""
    if entity is None or entity.ambiguous or not entity.ids or not release:
        return False
    try:
        day = date.fromisoformat(release[:10])
        first = date.fromisoformat(entity.first_work) if entity.first_work else None
        last = date.fromisoformat(entity.last_work) if entity.last_work else None
    except ValueError:
        return False
    cfg = actor_settings()
    if first is not None and first - day > timedelta(days=cfg.off_era_before_days):
        return True
    return last is not None and day - last > timedelta(days=cfg.off_era_after_days)


def writing_key(name: str) -> str:
    """只差平假名 / 片假名、全半角、新旧字、简繁、空格标点的是同一个写法."""
    return match_key(unicodedata.normalize("NFKC", name)).translate(_HIRAGANA_SHIFT)


def declared_total(names: Sequence[str]) -> tuple[bool, int | None]:
    """一份来源原名单的编辑备注: (名单是否只写了一部分, 写明的总人数)."""
    partial, total = False, None
    for name in names:
        text = unicodedata.normalize("NFKC", name)
        if match := _TOTAL_IN.search(text):
            partial, total = True, int(match[1])
        elif match := _MORE_IN.search(text):
            partial, total = True, len(names) + int(match[1])
        elif _PARTIAL_IN.search(text):
            partial = True
    return partial, total


@dataclass(frozen=True)
class PagePerson:
    """演员资料页 (身份核对已采用) 的作品表里有本片的人."""

    name: str
    sites: tuple[str, ...]
    names: tuple[str, ...] = ()
    """她的展示名与别名."""
    early: bool = False
    """本片发行日早于她各站最早的作品: 页面列了也不算数, 不自动加."""
    mentioned_by: str = ""
    """非空 = 她自己的页面没说什么, 是这位演员的素人百科页写她共演: 只当线索."""
    confirmed: tuple[str, ...] = ()
    """``sites`` 里身份记录 ``accepted`` 且作品证据 ``confirmed`` (不是只靠本片或只靠资料页补进来的片自证) 的站."""
    costars: tuple[str, ...] = ()
    """她自己页面上本片那一条写的共演者."""
    years_after: int = 0
    """本片比她库里别的片 (不含资料页补进的) 最晚一部晚了多少年, 年代没有对不上时为 0 (``db.repos.costars.ERA_GAP_YEARS``)."""
    birthday: str = ""
    same_work: bool = False
    """她页面上有发行日与片名都和本片一致的作品: 同番号另一部片的反证不算她的."""
    elsewhere: str = ""
    """非空 = 不是候选, 是同番号另一部片的资料页条目里的人 (写明哪一条), 见 ``rule_cast`` 的 ``elsewhere``."""
    unread: tuple[str, ...] = ()
    """``sites`` 里快照还没按现行解析重读过的站: 只当名单上已有人的佐证, 单凭它不补人、不进待审."""
    listed: bool = False
    """库里这部的名单上已有她, 当初只凭资料页补进: 页面身份仍核对得过、仍列着本片,
    又没查明是错的 (另一部片 / 官方名单齐全 / 早于出道) 就留着."""
    dates: tuple[str, ...] = ()
    """``sites`` 的页面上本片那一条写的日期."""
    works_from: str = ""
    works_to: str = ""
    """她库里其它作品 (不含本番号) 发售日的最早与最晚."""
    studios: tuple[str, ...] = ()
    """这些作品的片商, 含指到同一片商的全部写法."""
    kin: tuple[str, ...] = ()
    """别名或站点编号和她重合的另外几位演员."""
    page_names: tuple[str, ...] = ()
    """``sites`` 的演员页自己写的主名与别名."""


@dataclass
class CastRuling:
    removed: dict[str, str] = field(default_factory=dict)
    """从名单上拿掉的名字 -> 依据."""
    added: list[tuple[FilmActor, tuple[str, ...]]] = field(default_factory=list)
    """补进名单的人与给出他的来源键 (只凭演员页的是站名)."""
    entries: list[dict[str, Any]] = field(default_factory=list)
    """裁定后的全部共演记录."""


class _Film:
    def __init__(
        self,
        actors: Sequence[FilmActor],
        sources: Sequence[tuple[str, Sequence[FilmActor]]],
        entries: Sequence[Mapping[str, Any]],
        identity: Mapping[str, ActorEntity],
        approved: Collection[str],
        pages: Sequence[PagePerson],
        facts: PageFilmFacts | None = None,
    ) -> None:
        self.facts = facts  # (fork, Q270)
        self.identity = identity
        self.pages = pages
        self.approved = approved
        self.sources = [
            (key, list(found)) for key, found in sources if found and key.split(":", 1)[0] not in NON_INDEPENDENT_SITES
        ]
        extra = [FilmActor(name=str(e["name"])) for e in entries]
        self._matcher = costar_matcher(identity, [list(actors), *(found for _, found in self.sources), extra])

    def same(self, a: str, b: str) -> bool:
        if self._matcher.same(a, b):
            return True
        left = {writing_key(p) for p in self._matcher.pieces(a)}
        return bool(left & {writing_key(p) for p in self._matcher.pieces(b)})

    def has(self, name: str, among: Sequence[str]) -> bool:
        return any(self.same(name, other) for other in among)

    def _one_person(self, a: str, b: str) -> bool:
        """确认是同一人: 同一个写法、官方自己写在括号里的别名、唯一命中同一份演员资料."""

        def written(name: str) -> tuple[str, set[str]]:
            head, aliases = split_actor_aliases(name)
            return writing_key(head or name), {writing_key(n) for n in aliases}

        def one_id(name: str) -> frozenset[int]:
            entity = self.entity(name)
            return entity.ids if entity and not entity.ambiguous and len(entity.ids) == 1 else frozenset()

        (head_a, also_a), (head_b, also_b) = written(a), written(b)
        if head_a == head_b or head_a in also_b or head_b in also_a:
            return True
        return bool(one_id(a)) and one_id(a) == one_id(b)

    def people(self, names: Sequence[str]) -> list[str]:
        """同一个人写了两遍只算一位. 只按确认过的合: 同一个写法、官方自己写在括号里的别名、唯一命中同一份演员资料.

        几位共用的短名、演员库别名相近都不合: 合错了人数会碰巧对上, 把没列的人去掉."""

        out: list[str] = []
        for name in names:
            if not any(self._one_person(name, other) for other in out):
                out.append(name)
        return out

    def groups(self, name: str) -> set[str]:
        return {site_group(key) for key, found in self.sources if any(self.same(name, item.name) for item in found)}

    def official(self, name: str) -> bool:
        """官方名单里有没有她: 按人认, 不按字面认 (同一名单里她的两种写法, 比对时不连成一人)."""
        return any(
            self.same(name, item.name) or self._one_person(name, item.name)
            for key, found in self.sources
            if key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES
            for item in found
        )

    def entity(self, name: str) -> ActorEntity | None:
        return next((e for p in self._matcher.pieces(name) if (e := self.identity.get(p)) is not None), None)

    def page_sites(self, name: str) -> set[str]:
        """她自己的哪些资料页作品表有本片; 本片早于她最早的作品时一个都不算."""
        entity = self.entity(name)
        found = set(entity.film_pages if entity else ())
        other: set[str] = set()  # (fork, Q270) 那一条写的日期认不出是本片的站
        for person in self.pages:
            if any(self.same(name, known) for known in (person.name, *person.names)):
                if person.early:
                    return set()
                if self._dated_elsewhere(person):
                    other |= set(person.sites)
                else:
                    found |= set(person.sites)
        return found - other

    def _dated_elsewhere(self, person: PagePerson) -> bool:
        """(fork, Q270) 她页面上本片那一条写了日期, 按 ``judge_page_film`` 认不出是本片: 只有番号相同不算她演过."""
        if self.facts is None or not person.dates:
            return False
        matched, _ = judge_page_film(
            self.facts,
            page_dates=person.dates,
            same_work=person.same_work,
            works_from=person.works_from,
            works_to=person.works_to,
            works_studios=person.studios,
            renamed=(),
        )
        return not matched

    def page_groups(self, name: str) -> set[str]:
        return {site_group(s) for s in self.page_sites(name)}

    def independent_pages(self, name: str, list_group: str) -> list[str]:
        """与给名单的站不同一个来源组的资料页 (证实整份名单用)."""
        given = source_group(list_group.removesuffix("_film"))
        return sorted(s for s in self.page_sites(name) if source_group(s) != given)

    def corroborated(self, name: str) -> bool:
        return bool(self.page_groups(name) - self.groups(name))


def _group_lists(film: _Film) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for key, found in film.sources:
        names = out.setdefault(site_group(key), [])
        names.extend(item.name for item in found if not film.has(item.name, names))
    return out


def _agreed(
    film: _Film, lists: Mapping[str, list[str]], raw: Mapping[str, Sequence[str]], skip: Collection[str] = ()
) -> tuple[str, ...]:
    """两个以上独立站点组完全相同、且没有反证的那一批人; 有几批不同的就当没有."""
    notes = {key: declared_total(names) for key, names in raw.items()}
    partial = {site_group(key) for key, (flag, _) in notes.items() if flag}
    declared = max((total for _, total in notes.values() if total), default=0)
    voters = [g for g in lists if g not in MIRROR_GROUPS and g not in partial and g not in skip and lists[g]]

    def equal(a: list[str], b: list[str]) -> bool:
        return len(a) == len(b) and all(film.has(n, b) for n in a)

    found: list[list[str]] = []
    for i, first in enumerate(voters):
        for second in voters[i + 1 :]:
            if equal(lists[first], lists[second]) and not any(equal(lists[first], other) for other in found):
                found.append(lists[first])
    if len(found) != 1:
        return ()
    members = found[0]
    wiki = lists.get(_WIKI_GROUP, [])
    if declared > len(members) or (len(wiki) > len(members) and all(film.has(n, wiki) for n in members)):
        return ()
    for names in lists.values():
        if any(not film.has(n, members) and len(film.groups(n)) >= 2 for n in names):
            return ()
    return tuple(members)


def _seats_taken(
    film: _Film, person: PagePerson, lists: Mapping[str, list[str]], raw: Mapping[str, Sequence[str]]
) -> tuple[str, ...]:
    """(fork, Q296) 她要占的位置已经有主时返回影片各来源一致写的那批人, 否则为空. 三条同时成立: 列她的只有本人资料页这一个独立来源;
    影片各来源一致写着一批人; 她页面上本片那一条写的共演者全在这批人里、且正好比它少一位 (页面把其中一位换成了她). 页面没写共演者、
    或写的人数对不上时说明不了占的是谁的位置 (主演之外的配角), 不算."""
    if len({source_group(site) for site in person.sites}) != 1:
        return ()
    agreed = _agreed(film, lists, raw, skip=REFERENCE_ONLY_GROUPS)
    others = film.people([n for n in person.costars if not film.has(n, [person.name, *person.names])])
    if not others or len(others) != len(film.people(agreed)) - 1 or not all(film.has(n, agreed) for n in others):
        return ()
    return agreed


def _mirror_seat(
    film: _Film, name: str, lists: Mapping[str, list[str]], raw: Mapping[str, Sequence[str]]
) -> tuple[str, ...]:
    """(fork, Q296) 与 ``_seats_taken`` 同理, 给只有 javbus 写着的人用: 官方来源等两个以上独立站点组一致写着一批人, javbus 的名单
    人数相同、正好把其中一位换成了她时返回那批人, 否则空. 换下的那位可能就是她 (写法不同) 时不算."""
    agreed = _agreed(film, lists, raw, skip=REFERENCE_ONLY_GROUPS)
    if not agreed or not all(film.official(n) for n in agreed):
        return ()
    mirrored = film.people([n for group in MIRROR_GROUPS for n in lists.get(group, [])])
    rest = [n for n in mirrored if not film.same(n, name)]
    if len(mirrored) != len(film.people(agreed)) or len(rest) != len(mirrored) - 1:
        return ()
    if not all(film.has(n, agreed) for n in rest):
        return ()
    spellings = _spellings(film, name)
    if any(
        may_be_same_name(name, spellings, other, _spellings(film, other), writing_key)
        for other in agreed
        if not film.has(other, mirrored)
    ):
        return ()
    return agreed


def _entry_mismatch(
    film: _Film,
    person: PagePerson,
    listed: Sequence[str],
    raw_names: Mapping[str, Sequence[str]],
    pages: Sequence[PagePerson],
    *,
    trust_official: bool,
) -> str:
    """(fork, Q324) 她页面上本片那一条与影片来源两头对不上时返回反证说明, 否则为空. 几条同时成立: 列她的只有本人资料页这一个独立来源;
    条目点到了名单上的人; 条目漏了名单上多源一致的人 (官方名单列的, 或 javlibrary、javbus 之外两个以上独立站点组列的);
    又另列了影片来源原名单 (含男优) 与各人资料页都没有本片的人. 漏的与另列的可能是同一人换名的两边都不算.
    条目写了「ほか」「計N名」也照样算漏人 (存下的名单里说明已洗掉, 看不出来), 要漏人与另列无据两条同时成立才算.
    ``trust_official`` 为假 (官方署名查无其人) 时官方单独列的不算多源一致."""
    if len({source_group(site) for site in person.sites}) != 1:
        return ""
    others = [n for n in person.costars if not film.has(n, [person.name, *person.names])]
    if not others or not any(_mentions(film, others, n) for n in listed):
        return ""  # 与名单零交集另有反证管

    def independent(name: str) -> set[str]:
        return film.groups(name) - REFERENCE_ONLY_GROUPS - MIRROR_GROUPS

    omitted = [
        n
        for n in listed
        if ((trust_official and film.official(n)) or len(independent(n)) >= 2)
        and not film.has(n, others)
        and not _mentions(film, others, n)
    ]
    written = [n for names in raw_names.values() for n in names]
    paged = [p for p in pages if p is not person and not p.mentioned_by and set(p.sites) - set(p.unread)]
    extras = [
        n
        for n in others
        if not film.has(n, listed)
        and not film.has(n, written)
        and not any(film.has(n, [p.name, *p.names]) for p in paged)
    ]

    def alike(a: str, b: str) -> bool:
        return bool(may_be_same_name(a, _spellings(film, a), b, _spellings(film, b), writing_key))

    renamed = [(a, b) for a in omitted for b in extras if alike(a, b)]
    omitted = [n for n in omitted if all(n != a for a, _ in renamed)]
    extras = [n for n in extras if all(n != b for _, b in renamed)]
    if not omitted or not extras:
        return ""
    missing = "、".join(
        f"{n} ({'、'.join(sorted(film.groups(n))) if len(independent(n)) >= 2 else '官方名单'})" for n in omitted
    )
    return (
        "列她的只有她本人的资料页 (一个独立来源), 页面上本片那一条漏了影片多个来源都写的 "
        f"{missing}, 又另列了影片来源都没写、本人资料页也没列本片的 {'、'.join(extras)}"
    )


def _official_complete(film: _Film, listed: Sequence[str], stated: int | None) -> bool:
    """官方名单完整且人数对上: 某份官方名单按人 (同一人写两遍只算一位) 数出来等于片名写明的人数. 与现名单零交集的官方名单当误配."""
    official = [
        [item.name for item in found] for key, found in film.sources if key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES
    ]
    official = [names for names in official if any(film.has(n, listed) for n in names)]
    return stated is not None and any(len(film.people(names)) == stated for names in official)


def _leftover(film: _Film, a: Sequence[str], b: Sequence[str]) -> tuple[str, str] | None:
    """两份人数相同的名单, 去掉认得出的以后恰好各剩一人."""
    if len(a) != len(b):
        return None
    left = [n for n in a if not film.has(n, b)]
    right = [n for n in b if not film.has(n, a)]
    return (left[0], right[0]) if len(left) == 1 and len(right) == 1 else None


def _spellings(film: _Film, name: str) -> list[str]:
    """这个人的全部已知写法: 各来源括号里的别名、演员库与资料页的主名和别名."""
    out = [name]
    for _, found in film.sources:
        for item in found:
            head, aliases = split_actor_aliases(item.name)
            if film.same(head or item.name, name):
                out.extend([head, *aliases])
    entity = film.entity(name)
    if entity is not None:
        out.extend(entity.known_names)
    return [n for n in out if n]


def _renamed_to(film: _Film, entry: Mapping[str, Any], listed: Sequence[str]) -> str | None:
    """这条待审的名字是名单里某人的另一种写法时返回名单里的那个名字."""
    name = str(entry["name"])
    key = writing_key(name)
    for other in listed:
        if writing_key(other) == key:
            return other
    for source, found in film.sources:
        pair = _leftover(film, [item.name for item in found], listed)
        if pair is None or not film.same(pair[0], name):
            continue
        spellings = [writing_key(n) for n in _spellings(film, pair[1])]
        if key in spellings:
            return pair[1]
        # JavLibrary 有时给简体中文名: 姓 (前两个汉字) 对得上某个别名
        simplified = source.split(":", 1)[0] == "javlibrary" and _has_simplified_only_char(name) and len(key) >= 3
        if simplified and any(s[:2] == key[:2] for s in spellings):
            return pair[1]
    return None


def _full_name_for(film: _Film, name: str, listed: Sequence[str]) -> str | None:
    """官方只写名、名单已换成全名: 返回那个全名."""
    if not is_given_name(name) or film.has(name, listed):
        return None
    holders = [(key, [i.name for i in found]) for key, found in film.sources if any(i.name == name for i in found)]
    if not holders or not all(key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES for key, _ in holders):
        return None
    for _, names in holders:
        if not all(is_given_name(n) for n in names):
            continue  # 同一份名单里别人写的是全名: 这个短名不是「官方只写名」
        pair = _leftover(film, names, listed)
        if pair is not None and pair[0] == name and not is_given_name(pair[1]):
            return pair[1]
    return None


def _unknown_romaji_single(film: _Film, name: str) -> bool:
    """只写一个罗马字名、演员库里没有唯一对应实体的署名."""
    plain = re.sub(r"[（(].*?[）)]", "", name).strip()
    entity = film.entity(name)
    return plain.isascii() and len(plain.split()) == 1 and (entity is None or not entity.ids)


def _unverifiable(film: _Film, name: str) -> bool:
    """这个署名查无其人: 演员库里没有、或没有像样的资料与别的作品, 也没有资料页列本片.
    库里认不出的罗马字单名只看页面主人就写这个名字的资料页: 别人的别名撞上 (「MIZUKI」对某位的别名 Mizuki) 不说明这个署名查得到人."""
    entity = film.entity(name)
    if _unknown_romaji_single(film, name):
        key = writing_key(name)
        return not any(writing_key(p.name) == key and not p.early and not p.mentioned_by for p in film.pages)
    return not film.page_groups(name) and (entity is None or not entity.established)


def is_stand_in(credit: str) -> bool:
    """署名像占位 / 化名: 纯罗马字 (可带读音括号)、只写名、写着素人或「○○さん」. 完整姓名不算."""
    plain = re.sub(r"[（(].*?[）)]", "", credit).strip()
    return plain.isascii() or is_given_name(plain) or "素人" in credit or plain.endswith("さん")


def _written_alike(film: _Film, others: Mapping[str, list[str]], members: Sequence[str]) -> bool:
    """两个以上独立站点组把这批人写得一样 (只认写法, 不借演员库别名: 别名能把相近的署名接到别人名下)."""
    wanted = {writing_key(n) for n in members}
    alike = [g for g, names in others.items() if {writing_key(n) for n in names} == wanted]
    return len(alike) >= 2


def _one_known_person(film: _Film, name: str) -> bool:
    """整份名单里没被资料页证实的那一位能不能跟着采用: 完整姓名、演员库里只对应一个人、身份核对过、没有反证."""
    entity = film.entity(name)
    if entity is None or entity.ambiguous or len(entity.ids) != 1 or not entity.identity_verified:
        return False
    if any(p.early and film.same(name, p.name) for p in film.pages):
        return False
    return not is_stand_in(name)


def _romaji_matches(film: _Film, credit: str, name: str) -> bool:
    """罗马字署名对得上这个人 (她的假名写法或任一拉丁字母别名里的一段)."""
    wanted = romaji_keys(re.sub(r"[（(].*?[）)]", "", credit))
    if not wanted:
        return False
    found: set[str] = set()
    for spelled in _spellings(film, name):
        for piece in (spelled, *spelled.split()):
            found |= romaji_keys(piece)
    return any(key in other for key in wanted for other in found)


def _everyone_accounted(film: _Film, groups: Collection[str], kept: Sequence[str]) -> bool:
    """自查: 这些站点组的每一份名单, 列了几位就能在 ``kept`` 里对上几位 (一人只顶一位; 两个署名被认成同一人时对不上)."""
    for key, found in film.sources:
        if site_group(key) not in groups:
            continue
        free = list(kept)
        for written in {writing_key(item.name): item.name for item in found}.values():
            match = next((n for n in free if writing_key(n) == writing_key(written)), None)
            match = match or next((n for n in free if film.same(n, written)), None)
            if match is None:
                return False
            free.remove(match)
    return True


def _all_written(film: _Film, groups: Collection[str]) -> tuple[str, ...]:
    """这些站点组写过的每一个写法 (不换人时全部进待审, 一个都不能丢)."""
    written = [i.name for key, found in film.sources if site_group(key) in groups for i in found]
    return tuple({writing_key(n): n for n in written}.values())


def _real_cast_for_credits(
    film: _Film,
    lists: Mapping[str, list[str]],
    raw: Mapping[str, Sequence[str]],
    listed: Sequence[str],
    stated: int | None,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """官方署名全部查无其人时的真人名单: 两组以上一致的用它; 只有一组写了的, 过半的人自己的资料页有本片说明这份名单可信, 整份采用 (她自己的作品表没列本片不算反证)
    ; 其中同名两位或身份没核对的进待审. 不过半整个不换.
    完整姓名的署名还要两组以上写法一致, 单组的不换.

    返回 ``(换上的人, 定不下的人, 换上的人里只靠同一份名单过半证实的)``: 别的站列了、这次没换上的人一个都不能丢, 进待审; 对不齐人数时整个不换, 全部待审.
    """
    official = [
        item.name for key, found in film.sources if key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES for item in found
    ]
    if not official or not listed or not all(film.has(n, official) for n in listed):
        return (), (), ()
    if not all(_unverifiable(film, n) for n in official):
        return (), (), ()
    official_groups = {
        site_group(key) for key, _ in film.sources if key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES
    } | MIRROR_GROUPS
    others = {
        g: names
        for g, names in lists.items()
        if g not in official_groups and names and not any(film.has(n, official) for n in names)
    }
    stand_in = all(is_stand_in(n) for n in official)
    agreed = _agreed(film, others, raw, skip=official_groups)
    real: tuple[str, ...] = ()
    backed: tuple[str, ...] = ()
    if agreed and (stand_in or _written_alike(film, others, agreed)):
        real = agreed
    # 只有一组写了真人: 只对 DMM 只写名 / 化名的署名这样做 (普通全名署名可能就是资料不全的新人)
    elif stand_in and len(others) == 1:
        group, names = next(iter(others.items()))
        passed = tuple(n for n in names if film.independent_pages(n, group))
        if len(passed) * 2 > len(names):
            real = tuple(n for n in names if n in passed or _one_known_person(film, n))
            backed = tuple(n for n in real if n not in passed)
            # 官方写了罗马字的, 每个都要对得上名单里的一位
            romaji = [n for n in official if re.sub(r"[（(].*?[）)]", "", n).strip().isascii()]
            if not all(any(_romaji_matches(film, credit, n) for n in real) for credit in romaji):
                return (), _all_written(film, others), ()
            # 总人数不超过写明的人数: 超出的从没证实的人里往后退到待审
            while stated is not None and len(real) > stated and backed:
                real = tuple(n for n in real if n != backed[-1])
                backed = backed[:-1]
            if stated is not None and len(real) > stated:
                return (), _all_written(film, others), ()
    if not real:
        return (), (), ()
    waiting: list[str] = []
    for names in others.values():
        waiting.extend(n for n in names if not film.has(n, [*real, *waiting]))
    if not _everyone_accounted(film, set(others), [*real, *waiting]):
        return (), _all_written(film, others), ()
    return real, tuple(waiting), backed


def _disputed_credit(film: _Film, lists: Mapping[str, list[str]], listed: Sequence[str]) -> list[str]:
    """完整姓名的官方署名查无其人、别的站写的是别的名字 (人数相同) 又没换: 那些名字进待审, 由人认是改名还是另一个人."""
    official = [
        item.name for key, found in film.sources if key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES for item in found
    ]
    if not official or not all(_unverifiable(film, n) and not is_stand_in(n) for n in official):
        return []
    out: list[str] = []
    for names in lists.values():
        if len(names) == len(listed) and not any(film.has(n, official) for n in names):
            out.extend(n for n in names if not film.has(n, listed) and n not in out)
    return out


def _role_name_credit(film: _Film, lists: Mapping[str, list[str]], listed: Sequence[str]) -> list[str]:
    """(fork) 官方署名是角色名形态 (``トキトメー松本``) 或占位 / 只写名 (Q535 ``ナナ``)、查无其人、没换上人: 别的站写的真人名字进待审.

    两个以上站点组写法一致的在 ``_real_cast_for_credits`` 就换上了; 这里管的是只有一个来源的 (定不了, 由人认)."""
    official = [
        item.name for key, found in film.sources if key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES for item in found
    ]
    if not official or not all(film.has(n, official) for n in listed):
        return []
    if not all((is_role_name(n) or is_stand_in(n)) and _unverifiable(film, n) for n in official):
        return []
    out: list[str] = []
    for group, names in lists.items():
        if group not in MIRROR_GROUPS and not any(film.has(n, official) for n in names):
            out.extend(n for n in names if not film.has(n, [*listed, *out]))
    return out


def _outvoted_single_list(
    film: _Film, lists: Mapping[str, list[str]], raw: Mapping[str, Sequence[str]], listed: Sequence[str]
) -> tuple[str, ...]:
    """(fork) 官方没给名单、库里名单整份只有一个站点组给, 而另外两个以上独立站点组一致写着一个都对不上的另一批人 (人数相同):
    返回那一批人 (进待审, 由人认是改名还是另一个人); 不是这种情形返回空."""
    if not listed or any(key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES for key, found in film.sources if found):
        return ()
    groups = set().union(*(film.groups(n) for n in listed))
    if len(groups) != 1 or any(film.has(n, list(film.approved)) for n in listed):
        return ()
    agreed = _agreed(film, lists, raw, skip=groups)
    if len(agreed) != len(listed) or any(film.has(n, listed) for n in agreed):
        return ()
    others = {g: names for g, names in lists.items() if g not in groups}
    return agreed if _written_alike(film, others, agreed) else ()


def _written_exact(film: _Film, name: str) -> dict[str, str]:
    """各来源里这个写法 (按写法认, 不按演员库: 两个署名被认成同一人时也各记各的)."""
    wanted = writing_key(name)
    return {key: item.name for key, found in film.sources for item in found if writing_key(item.name) == wanted}


def _entry(film: _Film, name: str, status: str, reason: str) -> dict[str, Any]:
    written = {
        key: next(i.name for i in found if film.same(i.name, name))
        for key, found in film.sources
        if any(film.same(i.name, name) for i in found)
    }
    return {
        "name": name,
        "status": status,
        "reason": reason,
        "sources": list(written),
        "groups": list(dict.fromkeys(site_group(k) for k in written)),
        "written": written,
    }


def named_in(texts: Sequence[str]) -> set[str]:
    """文字里按名字边界能读出的全部写法键: 说明和标点处断开, 段内按空格、中点分词, 任意几个连续的词都算 (姓和名之间可能隔开)."""
    keys: set[str] = set()
    for text in texts:
        for part in _MENTION_BREAK.split(unicodedata.normalize("NFKC", text)):
            words = [word for word in _WORD_BREAK.split(part) if word]
            for start, end in combinations(range(len(words) + 1), 2):
                run = " ".join(words[start:end])
                keys.update((writing_key(run), writing_key(_HONORIFIC.sub("", run))))
    return keys


def _mentions(film: _Film, texts: Sequence[str], name: str) -> bool:
    """页面条目的共演者文字里写没写这个人: 条目常把几个人连同「妻：」「エキストラ：」这类说明写在一起, 要她的某个写法整个对上
    其中一个名字 (短别名是别人名字的一部分时不算点到)."""
    named = named_in(texts)
    return any(len(key := writing_key(n)) >= MIN_NAME_PART and key in named for n in _spellings(film, name))


def _crowded(film: _Film, listed: Sequence[str], candidates: Sequence[PagePerson], stated: int | None) -> str:
    """现名单只有一人, 而某个站的资料页要给它加两人以上 (多半是合集或同号另一部): 写明哪个站加几人; 没有为空.
    片名写明了人数、补完不超过它时不算: 名单本来就少了人."""
    if len(film.people(listed)) != 1:
        return ""
    if stated is not None and len(film.people([*listed, *(p.name for p in candidates)])) <= stated:
        return ""
    counts: Counter[str] = Counter()
    for name in film.people([p.name for p in candidates]):
        counts.update(next(p for p in candidates if p.name == name).sites)
    return "、".join(f"{site} 的资料页要给它加 {n} 人" for site, n in sorted(counts.items()) if n >= 2)


def _vouched(film: _Film, listed: Sequence[str], candidates: Sequence[PagePerson]) -> set[str]:
    """有页面条目把名单里唯一那位写成共演者时, 写那一条的人和条目里点到的人: 页面说的确实是这一部, 不算「一次加好几人」."""
    out: set[str] = set()
    for entry in candidates:
        if any(_mentions(film, entry.costars, n) for n in listed):
            out |= {p.name for p in candidates if p is entry or _mentions(film, entry.costars, p.name)}
    return out


def _ends(short: str, spellings: Sequence[str]) -> bool:
    """``short`` 整个是某个更长写法的末尾."""
    key = writing_key(short)
    return any((long := writing_key(n)) != key and long.endswith(key) for n in spellings)


def _born_apart(film: _Film, person: PagePerson, name: str) -> bool:
    """两边都是全名、生日都有而不同: 名相同也是两个人."""
    if is_given_name(person.name) or is_given_name(name):
        return False
    pairs = ((person.name, name), (name, person.name))
    if any(_ends(short, _spellings(film, other)) for short, other in pairs):  # 「美玲」对「花澤美玲」: 是只写名
        return False
    entity = film.entity(name)
    return bool(person.birthday and entity and entity.birthday and person.birthday != entity.birthday)


_LISTED_HELD = frozenset({"page_counter", "before_debut"})
"""(fork, Q567) 这几类待审落在名单上原有的人身上时, 记成 ``page_unmatched_listed`` (见 ``rule_cast`` 里的 ``pend``)."""


def _strangers(film: Any, person: PagePerson, listed: Sequence[str]) -> list[str]:
    """她页面上本片条目写的共演者与名单上 (她以外) 的人一个都对不上时返回这些共演者, 否则空."""
    others = [n for n in person.costars if not film.has(n, [person.name, *person.names])]
    rest = [n for n in listed if not film.same(n, person.name)]
    return others if others and rest and not any(_mentions(film, others, n) for n in rest) else []


def _counter_evidence(
    film: _Film, person: PagePerson, listed: Sequence[str], other_film: Collection[str], crowded: str
) -> list[str]:
    """这位资料页上的人不能自动补进名单的反证 (``aggregate/cast_counter.py``), 每条一句话."""
    out: list[str] = []
    if other_film and not person.same_work:
        out.append(f"本片有被身份判定排除的同番号来源 ({'、'.join(sorted(other_film))}), 同一番号是两部不同的片")
    if crowded:
        out.append(f"现名单只有一人, {crowded}")
    if person.years_after:
        out.append(f"年代对不上: 本片比她库里别的作品晚 {person.years_after} 年以上")
    if others := _strangers(film, person, listed):
        out.append(f"她页面上本片条目写的共演者是 {'、'.join(others)}, 与现名单没有一个相同")
    out.extend(
        f"可能与名单里的 {name} 是同一人 (名或读音对得上: {found})"
        for name, found in _same_name_candidates(film, person, listed)
    )
    return out


def _same_name_candidates(film: _Film, person: PagePerson, listed: Sequence[str]) -> list[tuple[str, str]]:
    """名单里可能就是她的人 ``(名字, 对得上的写法)`` (归 Q561 判, 这里不当反证)."""
    spellings = _spellings(film, person.name)
    return [
        (name, found)
        for name in listed
        if not _born_apart(film, person, name)
        and (found := may_be_same_name(person.name, spellings, name, _spellings(film, name), writing_key))
    ]


def _same_person_proof(film: _Film, person: PagePerson, listed: Sequence[str]) -> str:
    """(fork, Q561) 名单里与她名字相近、另有名字以外的证据 (演员库的别名 / 站点编号重合, 或两边生日同一天) 的那一位, 写成依据; 没有为空."""
    for name, _found in _same_name_candidates(film, person, listed):
        if any(film.same(name, other) for other in person.kin):
            return f"与名单里的 {name} 是同一人: 名字相近, 且演员库里别名或站点编号重合"
        entity = film.entity(name)
        if person.birthday and entity and entity.birthday == person.birthday:
            return f"与名单里的 {name} 是同一人: 名字相近, 且生日同为 {person.birthday}"
    return ""


def _film_check(film: _Film, person: PagePerson, facts: PageFilmFacts, listed: Sequence[str]) -> tuple[bool, str]:
    """页面上这条认不认得是本片 (``aggregate/page_film.py``). 换了名字: 名或读音对得上名单里某位, 或别名 / 站点编号重合."""
    others = [n for n in listed if not film.same(n, person.name)]
    spellings = _spellings(film, person.name)
    renamed = {
        name
        for name in others
        if not _born_apart(film, person, name)
        and may_be_same_name(person.name, spellings, name, _spellings(film, name), writing_key)
    }
    renamed.update(n for n in person.kin if film.has(n, others))
    return judge_page_film(
        facts,
        page_dates=person.dates,
        same_work=person.same_work,
        works_from=person.works_from,
        works_to=person.works_to,
        works_studios=person.studios,
        renamed=renamed,
    )


def _as_newcomer(person: PagePerson, film: _Film, approved: Collection[str]) -> PagePerson | None:
    """作为名单外的人可用的依据: 没重读过的页面不算; 一处都不剩时 ``None`` (用户采纳过的照旧)."""
    if not person.unread or person.listed or film.has(person.name, list(approved)):
        return person
    sites = tuple(s for s in person.sites if s not in person.unread)
    if not sites:
        return None
    return replace(person, sites=sites, confirmed=tuple(s for s in person.confirmed if s in sites))


def rule_cast(
    actors: Sequence[FilmActor],
    entries: Sequence[Mapping[str, Any]],
    sources: Sequence[tuple[str, Sequence[FilmActor]]],
    raw_names: Mapping[str, Sequence[str]],
    identity: Mapping[str, ActorEntity],
    *,
    stated: int | None = None,
    compilation: bool = False,
    approved: Collection[str] = (),
    suppressed: Collection[str] = (),
    pages: Sequence[PagePerson] = (),
    protected: Callable[[str], bool] = lambda _: False,
    other_film: Collection[str] = (),
    elsewhere: Sequence[tuple[str, str]] = (),
    excluded_lists: Sequence[tuple[Sequence[str], str]] = (),
    facts: PageFilmFacts | None = None,
) -> CastRuling:
    """规则见模块说明. ``actors`` / ``sources`` 只含非男演员; ``raw_names`` 是各来源没清洗过的署名 (读「ほか」备注);
    ``other_film`` 是同番号、被身份判定排除的来源站; ``elsewhere`` 是另一部同番号片里的人 ``(名字, 哪里写的)`` (另一部片的资料页条目、
    被排除来源的名单): 资料页来的候选在其中、她页面没有同日同名的本片、本片影片来源也没人列她时结案, 不进待审.
    ``facts`` 是本片的发售日与片商 (``aggregate/page_film.py``); 不给时不核对页面条目是不是本片.
    ``excluded_lists`` 是被排除来源的名单 (一个来源一项), 与现名单有共同的人的那一份不算另一部片."""
    film = _Film(actors, sources, entries, identity, approved, pages, facts)
    result = CastRuling(entries=[dict(e) for e in entries])
    if not film.sources or not actors:
        return result
    listed = [a.name for a in actors]
    lists = _group_lists(film)
    shared = "" if not elsewhere else elsewhere[0][1]  # (fork) 资料页条目说明这个番号还有另一部片
    elsewhere = [
        *elsewhere,
        *(
            (name, where)
            for names, where in excluded_lists
            if not any(film.has(name, listed) for name in names)
            for name in names
        ),
    ]

    def add(name: str, keys: tuple[str, ...], reason: str) -> None:
        found = next((i for _, items in film.sources for i in items if film.same(i.name, name)), None)
        item = found.model_copy(update={"name": name}) if found else FilmActor(name=name)
        result.added.append((item, keys))
        listed.append(name)
        result.entries = [e for e in result.entries if not film.same(str(e["name"]), name)]
        result.entries.append({**_entry(film, name, "adopted", reason), **({} if found else {"sources": list(keys)})})

    def remove(name: str, reason: str) -> None:
        result.removed[name] = reason
        listed.remove(name)

    def basis(name: str, reason: str) -> str:
        """结案与换人、补人凭什么, 写到能让人核对."""
        listed_by = "、".join(sorted(film.groups(name))) or "无影片来源"
        if reason == "same_person" and (proof := next((t for o, t in same_as.items() if film.same(o, name)), "")):
            return proof
        if reason == "mirror_only" and (agreed := seated.get(name)):
            return f"官方等来源一致写着 {'、'.join(agreed)}, javbus 把其中一位换成了她; 列她的只有 {listed_by}"
        if reason == "mirror_only":
            others = "、".join(g for g in _CORROBORATORS if lists.get(g) and not film.has(name, lists[g]))
            return f"素人百科有这部片、出演者里没有她 ({'、'.join(lists[_WIKI_GROUP])}); {others} 也有这部片、没有她; 不是总集编; 列她的只有 {listed_by}"
        if reason == "mirror_unchecked":
            why = (
                "是总集编"
                if compilation
                else "素人百科没取到这部片"
                if not lists.get(_WIKI_GROUP)
                else "avwiki / avbase 没有可对照的名单"
            )
            return f"只有 javbus 在官方之外写了她; {why}, 不算反证"
        if reason == "official_complete":
            return f"片名写明 {stated} 名, 官方名单正好 {stated} 名, 没有她"
        if reason in ("unverified_credit", "list_backed"):
            own = "、".join(sorted(film.page_sites(name))) or "无"
            credit = "、".join(
                item.name
                for key, found in film.sources
                if key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES
                for item in found
            )
            return f"官方署名 {credit} 查无其人; 列她的: {listed_by}; 本人资料页列了本片的站: {own}"
        if reason == "actor_pages" and (owner := next((o for n, o in mentioned.items() if film.same(n, name)), "")):
            return f"影片来源没列; {owner} 的素人百科页条目写了她也在本片, 演员库里身份核对过是本人, 没有反证"
        if reason == "actor_pages":
            unread = {s for p in pages if film.same(name, p.name) and not p.listed for s in p.unread}
            text = f"影片来源没列; 本人资料页列了本片原番号: {'、'.join(sorted(film.page_sites(name) - unread))}"
            doubt = next((why for other, why in doubts.items() if film.same(other, name)), "")
            return f"{text}; 已在名单里, 没查明是错的, 保留 ({doubt})" if doubt else text
        if reason == "other_film":
            where = next((text for other, text in foreign.items() if film.same(other, name)), "")
            return f"影片来源没列; 列的是同番号的另一部片: {where}" if where else ""
        return ""

    foreign: dict[str, str] = {}  # (fork) 按另一部片结案的 -> 哪里写的
    seated: dict[str, tuple[str, ...]] = {}  # (fork) 位置有主而结案的 javbus 署名 -> 各来源一致写的那批人
    doubts: dict[str, str] = {}  # (fork) 已在名单里、依据有疑点但没查明是错的 -> 疑点
    mentioned: dict[str, str] = {}  # (fork, Q565) 凭别人条目补进的 -> 写她的人
    same_as: dict[str, str] = {}  # (fork, Q561) 凭名字以外的证据认成名单里某人的 -> 依据

    def elsewhere_of(person: PagePerson) -> str:
        if any(p.same_work and film.same(p.name, person.name) for p in (*pages, person)):
            return ""
        names = [n for n in (person.name, *person.names) if pins_down(n)]
        return next(
            (where for other, where in elsewhere if pins_down(other) and any(film.same(n, other) for n in names)), ""
        )

    def pins_down(name: str) -> bool:
        """(fork) 这个写法认得出是哪一位: 只写名的、库里几位演员共用的不算."""
        entity = film.entity(name)
        return not is_given_name(name) and not (entity and entity.ambiguous)

    def close(name: str, reason: str) -> None:
        current = next((e for e in result.entries if film.same(str(e["name"]), name)), None)
        if current is None:
            result.entries.append(_entry(film, name, "withdrawn", reason))
        else:
            current.update(status="withdrawn", reason=reason)

    # 官方署名查无其人
    real, waiting, backed = _real_cast_for_credits(film, lists, raw_names, listed, stated)
    # 名单里有用户采纳过或受保护的人: 不自动换人 (只加不去会让同一个人出现两次), 新名字全部进待审
    kept = next((n for n in listed if film.has(n, list(approved)) or protected(n)), None) if real else None
    if kept is not None:
        for name in dict.fromkeys([*real, *waiting]):
            if (
                film.has(name, listed)
                or film.has(name, list(suppressed))
                or any(e["name"] == name for e in result.entries)
            ):
                continue
            entry = _entry(film, name, "pending", "single_source")
            entry["basis"] = f"名单里的 {kept} 是用户采纳过或受保护的, 不自动换人"
            result.entries.append(entry)
        waiting = ()
    elif real:
        replaced = [n for n in listed if not film.has(n, real)]
        for name in real:
            if not film.has(name, listed) and not film.has(name, list(suppressed)):
                add(
                    name,
                    tuple(k for k, f in film.sources if any(film.same(i.name, name) for i in f)),
                    "list_backed" if name in backed else "unverified_credit",
                )
        for name in replaced:
            if len(listed) > 1:
                remove(name, "unverified_credit")
                close(name, "unverified_credit")

    else:
        for name in _disputed_credit(film, lists, listed):
            if not any(e["name"] == name for e in result.entries):
                result.entries.append(_entry(film, name, "pending", "possible_rename"))
        # (fork) 名单定不了、别的来源写着别人: 名单不动, 那些名字进待审
        for reason, names in (
            ("role_name", _role_name_credit(film, lists, listed)),
            ("outvoted", _outvoted_single_list(film, lists, raw_names, listed)),
        ):
            for name in names:
                if film.has(name, list(suppressed)) or any(film.same(str(e["name"]), name) for e in result.entries):
                    continue
                entry = _entry(film, name, "pending", "single_source")
                written = "官方署名像角色名或只写名、查无其人" if reason == "role_name" else "现名单只有一个来源"
                entry["basis"] = f"{written} ({'、'.join(listed)}); {'、'.join(sorted(film.groups(name)))} 写的是她"
                result.entries.append(entry)

    # 写法不同 / 改名 / 只写名换成了全名
    for entry in result.entries:
        name = str(entry["name"])
        if entry["status"] != "pending" or name in listed:
            continue
        if full := _full_name_for(film, name, listed):
            # 全名只有抄 DMM 的站写着、她本人资料页也没列本片: 单一来源定不了是不是她, 短名留在待审
            if film.groups(full) - MIRROR_GROUPS or film.page_sites(full) or film.has(full, list(approved)):
                entry.update(status="withdrawn", reason="replaced_by_full_name")
            else:
                entry["basis"] = (
                    f"名单里的全名 {full} 只有 {'、'.join(sorted(film.groups(full))) or '库里原名单'} 写着, "
                    "她本人资料页没列本片: 单一来源定不了"
                )
        elif _renamed_to(film, entry, listed):
            entry.update(status="withdrawn", reason="same_person")

    # 换人时没换上的人一个都不能丢 (写明是谁列的, 由人认)
    for name in waiting:
        skip = film.has(name, listed) or film.has(name, list(suppressed))
        if not skip and not any(e["name"] == name for e in result.entries):
            result.entries.append(
                {**_entry(film, name, "pending", "single_source"), "written": _written_exact(film, name)}
            )

    # 去掉一位只凭硬依据 (模块说明). 官方署名查无其人时官方名单本身不可信, 不据它去人.
    complete = not real and _official_complete(film, listed, stated)
    official_present = not real and any(film.official(n) for n in listed)

    def rejection(name: str) -> str | None:
        if film.has(name, list(approved)) or protected(name) or film.official(name):
            return None
        if complete:
            return "official_complete"
        if mirror_case(name) and mirror_counter(name):
            return "mirror_only"
        return None

    def mirror_case(name: str) -> bool:
        if film.has(name, list(approved)) or protected(name) or film.official(name):
            return False
        return official_present and film.groups(name) == MIRROR_GROUPS and not film.corroborated(name)

    def mirror_counter(name: str) -> bool:
        """三件事分开: 素人百科没取到 / 没有这部片 / 有这部片但没列她; 只有第三种算反证."""
        wiki = lists.get(_WIKI_GROUP)
        if not wiki or film.has(name, wiki) or "sougouwiki" in film.page_sites(name) or compilation:
            return False
        return any(lists.get(g) and not film.has(name, lists[g]) for g in _CORROBORATORS)

    for name in [n for n in listed if film.groups(n)]:
        reason = rejection(name)
        if reason and len(listed) > 1:
            remove(name, reason)
            close(name, reason)
    for entry in result.entries:
        name = str(entry["name"])
        if entry["status"] not in ("pending", "adopted") or name in listed or film.has(name, listed):
            continue
        # 只有 JavLibrary 列的留待审不结案
        if entry.get("reason") != "reference_only" and (reason := rejection(name)):
            entry.update(status="withdrawn", reason=reason)

    # 只有 javbus 多写、又定不了的: 名单保持原样, 记待审写明缺什么
    javbus = [n for n in lists.get("javbus", []) if mirror_case(n) and not mirror_counter(n)]
    for name in javbus:
        if not compilation and not film.has(name, listed) and (agreed := _mirror_seat(film, name, lists, raw_names)):
            close(name, "mirror_only")
            seated[next(str(e["name"]) for e in result.entries if film.same(str(e["name"]), name))] = agreed
            continue
        current = next((e for e in result.entries if film.same(str(e["name"]), name)), None)
        if current is None:
            result.entries.append(_entry(film, name, "pending", "mirror_unchecked"))
        elif current["status"] in ("pending", "adopted") and current.get("reason") != "reference_only":
            current.update(status="pending", reason="mirror_unchecked")

    # 影片来源都没列、演员资料页有本片: 只有一个页面写的也能用, 有反证才不补 (待审或结案, 都记下原因).
    # 记录里的来源组按 ``actor_identity.source_group`` 算
    joining: list[PagePerson] = []
    other_entry: dict[str, str] = {}  # (fork, Q567) 条目判成另一部片的页面主人 -> 反证: 条目带出的共演一并不补
    on_list = list(listed)
    newcomers = [q for p in pages if not p.mentioned_by if (q := _as_newcomer(p, film, approved)) is not None]
    candidates = [
        p
        for p in pages  # (fork) 没重读过的页面也算: 一个番号挂了好几个人本身就是反证
        if not p.mentioned_by
        and not elsewhere_of(p)
        and not any(film.has(n, on_list) or film.groups(n) or film.has(n, list(suppressed)) for n in (p.name, *p.names))
    ]
    crowded = _crowded(film, on_list, candidates, stated)
    vouched = _vouched(film, on_list, candidates)

    def hold(person: PagePerson, reason: str, why: str, *, disproved: bool = False) -> None:
        # (fork) 页面核对过、说不出错在哪的不从名单上拿掉. (Q517) 条目写的共演者与名单上别的人一个都对不上是说得出的反证:
        # 库里旧值不是证据, 按新补的人办
        if person.listed and person.confirmed and not _strangers(film, person, on_list):
            doubts[person.name] = why
            add(person.name, person.sites, "actor_pages")
            return
        pend(person, reason, why, disproved=disproved)

    def pend(person: PagePerson, reason: str, why: str, *, disproved: bool = False) -> None:
        # (fork, Q567, 清单 E-09) ``disproved``: 页面条目对不上 (共演者零交集、位置上另有其人)、年代对不上、同番号是另一部片,
        # 这样的新人直接不补、留依据, 不进待审; 名单上原有的, 「可能是名单里某人」(归 Q561) 与只是分不清哪位多出来的仍交人定
        if person.listed and reason in _LISTED_HELD:
            # (fork, Q567) 名单上原有、撤下待人定的记成 ``page_unmatched_listed``: 下次重算 (``db/repos/costars.page_listed``) 仍认得她原在
            # 名单上, 不会被当成新人按反证直接不补 (两遍结果一样); 具体是哪条反证写在依据里
            reason, why = "page_unmatched_listed", f"库里名单上有她, 待审里定; {why}"
        status = "withdrawn" if disproved and reason == "page_counter" and not person.listed else "pending"
        entry = _entry(film, person.name, status, reason)
        entry["basis"] = f"本人资料页列了本片的站: {'、'.join(sorted(person.sites))}; {why}"
        groups = list(dict.fromkeys(map(source_group, person.sites)))
        result.entries = [e for e in result.entries if not film.same(str(e["name"]), person.name)]
        result.entries.append({**entry, "sources": list(person.sites), "groups": groups})

    for person in newcomers:
        groups = list(dict.fromkeys(source_group(s) for s in person.sites))
        names = (person.name, *person.names)
        if any(film.has(n, listed) or film.groups(n) or film.has(n, list(suppressed)) for n in names):
            continue
        if any(film.has(n, [p.name for p in joining]) for n in names):
            continue
        if proof := _same_person_proof(film, person, listed):  # (fork, Q561, 用户 12-31) 名字相近且另有证据
            same_as[person.name] = proof
            close(person.name, "same_person")
            continue
        # 页面自己写的名字已在本片名单上: 列本片的这一页说的是名单上那位 (演员库里她采用了别人的页), 不是新人.
        # 库里本片已有她的 (``listed``) 不在此列: 这一条只管提新人, 不撤人
        known = person.listed or film.has(person.name, list(approved))
        if not known and any(film.has(n, listed) for n in person.page_names):
            continue
        if film.has(person.name, list(approved)):  # 用户在待审里采纳过
            add(person.name, person.sites, "approved")
        elif where := elsewhere_of(person):
            foreign[person.name] = where
            close(person.name, "other_film")
        elif person.early and person.listed:
            pend(person, "before_debut", "反证: 本片发行早于她页面上最早的作品")
        elif person.early:
            entry = _entry(film, person.name, "withdrawn", "before_debut")
            result.entries.append({**entry, "sources": list(person.sites), "groups": groups})
        elif complete:
            close(person.name, "official_complete")
        elif is_given_name(person.name):  # 只写名 (演员页可能挂错人): 交人工
            entry = _entry(film, person.name, "pending", "short_name")
            result.entries.append({**entry, "sources": list(person.sites), "groups": groups})
        elif agreed := _seats_taken(film, person, lists, raw_names):  # (fork, Q296)
            pend(
                person,
                "page_counter",
                f"反证: 列她的只有她本人的资料页 (一个独立来源), 页面上的共演者之外那个位置影片各来源一致写的是别人: {'、'.join(agreed)}",
                disproved=not _same_name_candidates(film, person, on_list),
            )
        elif gap := _entry_mismatch(film, person, on_list, raw_names, pages, trust_official=not real):  # (fork, Q324)
            other_entry[person.name] = gap
            pend(person, "page_counter", f"反证: {gap}", disproved=not _same_name_candidates(film, person, on_list))
        else:
            if strangers := _strangers(film, person, on_list):
                # (fork, Q567 第四轮, CLUB-254 / HUNBL-156) 条目写的共演者与现名单一个都对不上: 条目是另一部片, 它带出的共演一并不补
                other_entry[person.name] = f"她页面上本片条目写的共演者是 {'、'.join(strangers)}, 与现名单没有一个相同"
            against = [
                *_counter_evidence(film, person, on_list, other_film, "" if person.name in vouched else crowded),
                *(
                    [f"这个番号还有另一部片 ({shared}), 她的页面没写日期与片名"]
                    if shared and not person.same_work
                    else []
                ),
            ]
            matched, evidence = (True, "") if facts is None else _film_check(film, person, facts, on_list)
            note = "" if matched else f"; 认不出页面这条是不是本片: {evidence}"
            if not matched and person.listed and person.confirmed:
                # (Q517) 认不出页面这条是本片, 就没有留在名单里的依据: 撤下记待审, 由用户定
                pend(person, "page_unmatched_listed", f"库里名单上有她, 待审里定{note}")
            elif against:
                disproved = bool(
                    _strangers(film, person, on_list) or person.years_after or (other_film and not person.same_work)
                ) and not _same_name_candidates(film, person, on_list)
                hold(person, "page_counter", "反证: " + "; ".join(against) + note, disproved=disproved)
            elif not person.confirmed:
                hold(
                    person,
                    "page_unverified",
                    "这些页的身份没核对过 (没有作品 / 编号 / 署名佐证, 或佐证只有本片), 不自动补" + note,
                )
            elif not matched:
                pend(person, "page_unmatched", evidence)
            else:
                joining.append(person)
    # 补完超过片名写明的人数: 分不出哪一位是多的, 全部转人工, 一位都不直接写进名单
    total = len(film.people(listed)) + len(joining)
    for person in joining:
        if stated is None or total <= stated or person.listed:
            add(person.name, person.sites, "actor_pages")
            continue
        entry = _entry(film, person.name, "pending", "count_mismatch")
        entry["basis"] = (
            f"片名写明 {stated} 名, 名单已有 {len(film.people(listed))} 名; "
            f"本人资料页列了本片的站: {'、'.join(sorted(film.page_sites(person.name)))}"
        )
        result.entries = [e for e in result.entries if not film.same(str(e["name"]), person.name)]
        result.entries.append(
            {**entry, "sources": list(person.sites), "groups": list(dict.fromkeys(map(source_group, person.sites)))}
        )
    # 别人页面写的共演: 演员库里身份核对过、没有反证的补进名单 (Q565 / Q560, 清单 R-01、B-12), 其余只进待审
    mentions = [p for p in pages if p.mentioned_by]
    brought: list[PagePerson] = []
    for person in mentions:
        names = (person.name, *person.names)
        known = [*listed, *(str(e["name"]) for e in result.entries), *(p.name for p in brought), *suppressed]
        if any(film.has(n, known) or film.groups(n) for n in names):
            continue
        if complete:
            close(person.name, "official_complete")
            continue
        if where := elsewhere_of(person):
            foreign[person.name] = where
            close(person.name, "other_film")
            continue
        gaps = {  # (fork, Q567) 写了她的每一条条目 -> 判成另一部片的反证 (没判成的是空串)
            p.mentioned_by: next((g for owner, g in other_entry.items() if film.same(owner, p.mentioned_by)), "")
            for p in mentions
            if film.same(p.name, person.name)
        }
        if gaps and all(gaps.values()):
            # (fork, Q567, 清单 E-09) 写了她的条目都判成另一部片 (``_entry_mismatch``、共演者零交集): 条目里的共演一并不补, 留依据
            entry = _entry(film, person.name, "withdrawn", "page_counter")
            why = "; ".join(dict.fromkeys(gaps.values()))
            entry["basis"] = f"只有 {'、'.join(gaps)} 的素人百科页条目写了她; 那条条目不是本片 ({why}), 一并不补"
            result.entries.append({**entry, "sources": ["sougouwiki"], "groups": [source_group("sougouwiki")]})
            continue
        entity = film.entity(person.name)
        release = facts.release if facts else None
        if not (
            entity and entity.identity_verified and not entity.placeholder and entity.gender is not ActorGender.MALE
        ):
            why = "演员库里没核对过她, 核不过是不是真人女演员"
        elif protected(person.name):
            why = "带变性 / 伪娘标记"
        elif not film.has(person.mentioned_by, listed):
            why = "写这一句的人不在本片名单上"
        elif is_given_name(person.name) or any(is_given_name(n) or is_stand_in(n) for n in listed):
            why = "只写名, 定不下是不是名单里某位"
        elif same := _same_name_candidates(film, person, listed):
            why = "可能与名单里的 " + "、".join(n for n, _ in same) + " 是同一人"
        elif off_era(entity, release):
            why = "年代对不上"
        elif (shared or other_film) and not person.same_work:
            why = "这个番号还有另一部片, 分不清条目写的是哪一部"
        else:
            brought.append(person)
            continue
        entry = _entry(film, person.name, "pending", "single_source")
        entry["basis"] = f"{person.mentioned_by} 的素人百科页条目里写了她也在本片; {why}"
        result.entries.append({**entry, "sources": ["sougouwiki"], "groups": [source_group("sougouwiki")]})
    # 补完超过片名写明的人数: 分不出哪一位是多的, 全部转人工
    over = stated is not None and len(film.people([*listed, *(p.name for p in brought)])) > stated
    for person in brought:
        mentioned[person.name] = person.mentioned_by
        if not over:
            add(person.name, ("sougouwiki",), "actor_pages")
            continue
        entry = _entry(film, person.name, "pending", "count_mismatch")
        entry["basis"] = f"片名写明 {stated} 名; {person.mentioned_by} 的素人百科页条目里写了她, 加上会超过人数"
        result.entries.append({**entry, "sources": ["sougouwiki"], "groups": [source_group("sougouwiki")]})
    for entry in result.entries:
        if text := basis(str(entry["name"]), str(entry["reason"])):
            entry["basis"] = text
        elif entry["reason"] == "same_person" and (other := _renamed_to(film, entry, listed)):
            entry["basis"] = (
                f"与名单里的 {other} 是同一人 (写法相同 / 别名 / 简体名姓对得上); 写这个名字的: {'、'.join(entry['sources'])}"
            )
        elif entry["reason"] == "replaced_by_full_name" and (full := _full_name_for(film, str(entry["name"]), listed)):
            entry["basis"] = (
                f"官方只写名 {entry['name']}, 名单里已是全名 {full}; 写全名的: {'、'.join(sorted(film.groups(full)))}"
            )
    # 官方只写罗马字单名、库里认不出是谁的, 不为它新建演员; 换上别人之后记待审: 是不是名单里某位定不下, 留给人看.
    # 以前已结案、来源与写法没变的行写库时原样保留 (``db.repos.costars._kept_rows``): 只凭「库里认不出」不重开
    for entry in result.entries:
        name = str(entry["name"])
        if (entry["status"], entry["reason"]) == ("withdrawn", "unverified_credit") and _unknown_romaji_single(
            film, name
        ):
            entry.update(status="pending", reason="short_name")
            entry["basis"] = f"{entry.get('basis', '')}; 只写罗马字单名, 演员库里认不出是谁".lstrip("; ")
    return result
