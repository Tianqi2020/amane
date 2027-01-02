"""(fork) 一对疑似同一人的演员, 库里已有的材料能不能直接说明「不构成同一人的证据」; 纯函数, 不读库.

待审留给材料互相矛盾、程序定不下来的. 下面两种情形再看多少遍也看不出新东西, 不提待审, 已有的撤回:

- **站点把两人分开**: 没有任何站把两人当成一个人 (同一个页面、把一方的片列进另一方的作品表、用另一方的名字作页面主名; 两人手里
  是同一页、页上列着两人的展示名、一方采用着它也算同一个页面, 见 ``pages_listing_both``), 而至少
  ``NOT_SAME_MIN_GROUPS`` 个独立站点组各有两人各自的页面 (sougouwiki 的页面也算), 并且满足其一: 再多一个站点组分开; 给两人各立一页的站在一方的页面上列着另一方的名字;
  列着两个名字的页面的作品表里有本人的片、没有对方的; 身高三围相差很大. 只差一个名字: 资料站的别名栏记的是用过的名字, 同名的两个人各自都用过它.
- **只靠弱名连上**: 两边共同的名字全是只有名没有姓的写法、多人共用的别名, 或 (有站给两人各立一页、身材相差很大时) 比对键不足
  ``SHORT_NAME_MIN_KEY`` 个字符的名字; 没有共同的名字、只是读音对得上时, 有一方只有名没有姓、而库里已有其它站的可信快照 (查过, 没有站互列) 就算.

生日不同不当依据 (资料站的生日普遍不真实). 撤回不是「判定不是同一人」: 以后有了新材料照常再提.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING

from ..enums import SiteName
from ..utils.name_key import match_key
from .actor_dup import NOT_SAME_MIN_GROUPS, normalize_id
from .actor_identity import source_group, witness_group
from .actor_second_evidence import EXCLUDED_SITES, SPLIT_ID_KEYS, SecondEvidence, Side
from .name_keyed_pages import NAME_KEYED_SITES
from .name_strength import SHORT_NAME_MIN_KEY, is_given_only

if TYPE_CHECKING:
    from ..crawlers.actor import ActorMetadata

__all__ = [
    "PageList",
    "PairSide",
    "common_names",
    "page_ref",
    "pages_listing_both",
    "pages_sharing_id",
    "profiles_apart",
    "settle_pair",
]


APART_PROFILE_GROUPS = 3
APART_PROFILE_YEARS = 2
APART_PROFILE_CM = 5
"""(fork, Q569, 我们定的) 判两个人要: 每边几个独立站点组写同一个生日, 两边生日差几年、身高差几厘米起."""


@dataclass(frozen=True)
class PageList:
    """一方采信的一个页面: 站、页面列着的名字、作品表 (折叠后的番号)."""

    site: str
    names: frozenset[str]
    """比对键."""
    films: frozenset[str]
    url: str = ""


@dataclass(frozen=True)
class PairSide:
    name: str
    names: tuple[str, ...]
    """展示名、库里别名与采信页面上的全部名字."""
    films: frozenset[str]
    """库里出演的影片 (折叠后的番号)."""
    pages: tuple[PageList, ...] = ()


def common_names(a: PairSide, b: PairSide) -> list[str]:
    """两边共同的名字 (按比对键, 取 ``a`` 的写法)."""
    theirs = {match_key(n) for n in (b.name, *b.names)}
    return list({k: n for n in (a.name, *a.names) if (k := match_key(n)) and k in theirs}.values())


def _apart_on_page(owner: PairSide, other: PairSide) -> str | None:
    """列着两个名字的页面, 作品表里有本人的片而没有对方的: 站点收的是本人用过的名字, 不是对方这个人."""
    key = match_key(other.name)
    for page in owner.pages:
        own = page.films & owner.films
        if key in page.names and own and other.films and not page.films & other.films:
            return f"{page.site} 的页面列着「{other.name}」, 作品表有 {owner.name} 的 {len(own)} 部, 没有 {other.name} 的片"
    return None


def _wiki_apart(a: PairSide, b: PairSide, weak: Collection[str]) -> bool:
    """sougouwiki 给两人各立一页 (改过名的只有一页, 旧名跳转过去): 网址不同、不互相列着对方、没有把一方的片列进另一方的页面; 弱名一方的页面要有她的片."""
    one, two = (next((p for p in side.pages if p.site == str(SiteName.SOUGOUWIKI)), None) for side in (a, b))
    if one is None or two is None or not one.url or not two.url or one.url == two.url:
        return False
    if (
        (match_key(b.name) in one.names and match_key(a.name) in two.names)
        or one.films & b.films
        or two.films & a.films
    ):
        return False
    known = {match_key(n) for n in weak}
    return all(match_key(s.name) not in known or bool(p.films & s.films) for s, p in ((a, one), (b, two)))


def page_ref(site: str, meta: ActorMetadata) -> str:
    """同一个外部页的认法: 站点编号, 没有就看网址."""
    key = SPLIT_ID_KEYS.get(site, site)
    return normalize_id(key, meta.provider_ids.get(key)) or (meta.source_url or "").strip()


def pages_listing_both(
    a: Side,
    b: Side,
    held: tuple[Mapping[str, ActorMetadata], Mapping[str, ActorMetadata]],
    *,
    weak_names: Collection[str] = (),
) -> list[str]:
    """站点把两人列在同一页的站: 两人手里的快照是同一个外部页 (站点编号或网址相同), 页上 (主名、现名、别名) 列着两人的展示名,
    至少一方采用着这一页 (``Side.snapshots``, 只填空的不算).

    另一方没采用也算: 多半是这一页判给了对方 (``handlers/actor_borrowed_name.py`` 的 ``borrowed_pages``、合并审核未结的共有页),
    这正是两人是不是同一人要人看的地方. ``held``: 两人手里的快照 (``Actor.raw``), 调用方先去掉作品比对判定不是本人的站;
    展示名是弱名 (``weak_names``) 的、按罗马字归页的站不算."""
    keys = {match_key(a.name), match_key(b.name)}
    if "" in keys or len(keys) < 2 or keys & {match_key(n) for n in weak_names}:
        return []
    found: list[str] = []
    for site in sorted(held[0].keys() & held[1].keys()):
        if site in EXCLUDED_SITES or site in NAME_KEYED_SITES:
            continue
        adopted = a.snapshots.get(site) or b.snapshots.get(site)
        one, two = held[0][site], held[1][site]
        if adopted is None or not (ref := page_ref(site, one)) or ref != page_ref(site, two):
            continue
        names = {match_key(n) for n in (adopted.name, adopted.current_name, *adopted.aliases) if n}
        if keys <= names:
            found.append(site)
    return found


def pages_sharing_id(held: tuple[Mapping[str, ActorMetadata], Mapping[str, ActorMetadata]]) -> list[str]:
    """(fork, Q328) 两人手里的快照给着同一个站点编号的站 (``held`` 同 ``pages_listing_both``; 按名归页的站不算, 只有网址的不算).

    一方那页常因合并待审挂起、没采用, 第二条证据里看不到它; 按「只靠弱名」撤回「两人同一编号」的待审后, 页面一直挂着没人结案."""
    found: list[str] = []
    for site in sorted(held[0].keys() & held[1].keys()):
        if site in EXCLUDED_SITES or site in NAME_KEYED_SITES:
            continue
        key = SPLIT_ID_KEYS.get(site, site)
        one, two = (normalize_id(key, side[site].provider_ids.get(key)) for side in held)
        if one and one == two:
            found.append(site)
    return found


def _agreed_profile(held: Mapping[str, ActorMetadata]) -> tuple[date, int] | None:
    """(fork, Q569) 这一边各站一致写的完整生日与身高: 只有一个完整生日、至少 ``APART_PROFILE_GROUPS`` 个独立站点组写它、有身高."""
    days: dict[date, set[str]] = {}
    heights: list[int] = []
    for site, meta in held.items():
        if meta.height:
            heights.append(meta.height)
        with suppress(ValueError):  # 没写全 (只有年份、00 月日) 的生日不算
            days.setdefault(date.fromisoformat(meta.birthday or ""), set()).add(witness_group(site))
    if len(days) != 1 or not heights:
        return None
    ((day, groups),) = days.items()
    return (day, sorted(heights)[len(heights) // 2]) if len(groups) >= APART_PROFILE_GROUPS else None


def profiles_apart(held: tuple[Mapping[str, ActorMetadata], Mapping[str, ActorMetadata]]) -> str | None:
    """(fork, Q569) 两边的资料各自被多站一致写定、生日年份与身高都对不上: 是两个人, 不管有没有站把两个名字列在一页; 否则 ``None``."""
    a, b = _agreed_profile(held[0]), _agreed_profile(held[1])
    if a is None or b is None or abs(a[0].year - b[0].year) < APART_PROFILE_YEARS:
        return None
    if abs(a[1] - b[1]) < APART_PROFILE_CM:
        return None
    return f"多个站一致写的资料对不上: 生日 {a[0]} / {b[0]}, 身高 {a[1]} / {b[1]}, 是两个人"


def settle_pair(
    a: PairSide,
    b: PairSide,
    evidence: SecondEvidence,
    *,
    shared: Collection[str] = (),
    far: Collection[str] = (),
    weak_names: Collection[str] = (),
    same_page: Collection[str] = (),
) -> str | None:
    """不构成同一人证据的理由 (见模块说明); 定不下来返回 ``None``.

    ``shared``: 两边共同的名字里多人共用的; ``far``: 差别很大的身高三围; ``weak_names``: 两人展示名里的弱名 (与 ``find_second_evidence`` 同一份);
    ``same_page``: 站点把两人列在同一页的站 (``pages_listing_both``): 有就定不下来, 交人工."""
    if same_page or evidence.main_named or any(e.kind != "alias" for e in evidence.items):
        return None
    sites = evidence.apart_sites | ({str(SiteName.SOUGOUWIKI)} if _wiki_apart(a, b, weak_names) else set())
    apart = {source_group(site) for site in sites}
    if not evidence.items:
        common = common_names(a, b)
        multi = {match_key(n) for n in shared}
        weak = [
            n
            for n in common or (a.name, b.name)
            if is_given_only(n)
            or match_key(n) in multi
            or ((evidence.split or far) and len(match_key(n)) < SHORT_NAME_MIN_KEY)
        ]
        if weak and (len(weak) == len(common) if common else evidence.snapshot_count):
            return f"只靠单独一个名或多人共用的名字 ({'、'.join(weak)}) 连上, 不算同一人的证据"
    if len(apart) < NOT_SAME_MIN_GROUPS:
        return None
    base = f"{'、'.join(sorted(sites))} 各有两人各自的页面, 没有站把两人当成一个人"
    if len(apart) > NOT_SAME_MIN_GROUPS:
        return base
    if evidence.listed_apart:
        return f"{base}; {'、'.join(evidence.listed_apart)} 只把对方的名字列为用过的名字"
    if (why := _apart_on_page(a, b) or _apart_on_page(b, a)) is not None:
        return f"{base}; {why}"
    if far:
        return f"{base}; 身材相差很大: {'、'.join(far)}"
    return None
