"""(fork) 一对疑似同一人的演员, 库里已有的材料能不能直接说明「不构成同一人的证据」; 纯函数, 不读库.

待审留给材料互相矛盾、程序定不下来的. 下面两种情形再看多少遍也看不出新东西, 不提待审, 已有的撤回:

- **站点把两人分开**: 没有任何站把两人当成一个人 (同一个页面、把一方的片列进另一方的作品表、用另一方的名字作页面主名), 而至少
  ``NOT_SAME_MIN_GROUPS`` 个独立站点组各有两人各自的页面 (sougouwiki 的页面也算), 并且满足其一: 再多一个站点组分开; 给两人各立一页的站在一方的页面上列着另一方的名字;
  列着两个名字的页面的作品表里有本人的片、没有对方的; 身高三围相差很大. 只差一个名字: 资料站的别名栏记的是用过的名字, 同名的两个人各自都用过它.
- **只靠弱名连上**: 两边共同的名字全是只有名没有姓的写法、多人共用的别名, 或 (有站给两人各立一页、身材相差很大时) 比对键不足
  ``SHORT_NAME_MIN_KEY`` 个字符的名字; 没有共同的名字、只是读音对得上时, 有一方只有名没有姓、而库里已有其它站的可信快照 (查过, 没有站互列) 就算.

生日不同不当依据 (资料站的生日普遍不真实). 撤回不是「判定不是同一人」: 以后有了新材料照常再提.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass

from ..enums import SiteName
from ..utils.name_key import match_key
from .actor_dup import NOT_SAME_MIN_GROUPS
from .actor_identity import source_group
from .actor_second_evidence import SecondEvidence
from .name_strength import SHORT_NAME_MIN_KEY, is_given_only

__all__ = ["PageList", "PairSide", "common_names", "settle_pair"]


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


def settle_pair(
    a: PairSide,
    b: PairSide,
    evidence: SecondEvidence,
    *,
    shared: Collection[str] = (),
    far: Collection[str] = (),
    weak_names: Collection[str] = (),
) -> str | None:
    """不构成同一人证据的理由 (见模块说明); 定不下来返回 ``None``.

    ``shared``: 两边共同的名字里多人共用的; ``far``: 差别很大的身高三围; ``weak_names``: 两人展示名里的弱名 (与 ``find_second_evidence`` 同一份)."""
    if evidence.main_named or any(e.kind != "alias" for e in evidence.items):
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
