"""(fork) 一个演员条目混了两个人: 按官方女优编号 (DMM) 判能不能拆; 纯函数, 不读库.

自动拆要四条全部满足, 缺一条只进待审或不动:

1. 条目名下影片的署名里有两个官方编号 (三个以上转待审);
2. 两个编号的主名相同或都是通用名, 或者把两个名字联系在一起的独立来源组不到两个 (同时写着两个名字的页面, 加上官方署名
   ``甲（乙）``; 单一来源不采用);
3. 没有任何一组本人页面 (不是按名字归页的站) 的作品表同时盖住两边的片子; 有一组盖住就转审核 (与其它证据冲突, 不自动拆);
4. 有说是两个人的证据: 两个资料站条目各写着其中一个编号; 或两个编号署的名字不同, 且两边页面生日年份差 ``BIRTHDAY_GAP_YEARS`` 年以上.
   生日只是辅助, 不单独定案: 同名的两个编号只有生日不同的不拆.

同名两个编号合成一人 (不拆也不提): 本人页面作品表盖住两边与官方署名 ``甲（乙）`` 合起来至少两个独立来源组, 主名是这个名字的页面
生日年份不冲突, 也没有两个资料站条目各写一个编号.
同一部片里两个编号都署了 (DMM 重复登记) 不算两个人. 只靠改名、重复登记凑出两个编号的不动也不报.

拆开时: 分出去的一位, 署名括号里有别的名字用那个名字; 否则署名主名与原条目不同且没人用就直接用, 同名或被占用时加年份.
混页 (作品全是一边的、主名是另一边的) 两边都不用. 没有官方编号的片, 至少两个独立来源组署分出去那一位才跟着搬.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .actor_dup import normalize_id
from .actor_identity import fold_number, identity_key, source_group
from .actor_site_ids import credit_parts
from .name_keyed_pages import NOT_OWN_PAGE_SITES
from .name_strength import is_generic_name
from .page_claims import identity_key_of

__all__ = [
    "BIRTHDAY_GAP_YEARS",
    "SplitFilm",
    "SplitPage",
    "SplitPlan",
    "is_mixed_page",
    "page_mark",
    "plan_split",
    "year_marked_name",
]

BIRTHDAY_GAP_YEARS = 5


@dataclass(frozen=True)
class SplitFilm:
    metadata_id: int
    number: str
    release: str | None
    credits: tuple[tuple[str, str], ...]
    """归到本条目的带编号署名: ``(编号, 署名原文)``."""
    locked: bool = False
    """用户锁了这部片的演员名单."""
    written: tuple[tuple[str, str], ...] = ()
    """没有官方编号署名的片: 各网上来源写着的 ``(来源组, 名字比对键)``."""


@dataclass(frozen=True)
class SplitPage:
    site: str
    name: str
    other_names: tuple[str, ...] = ()
    fanza: str = ""
    films: frozenset[str] = frozenset()
    """作品番号 (``fold_number``)."""
    birth_year: int | None = None
    adopted: bool = True
    """身份核对采用着的页面 (没有记录的算采用)."""


@dataclass(frozen=True)
class SplitPlan:
    action: str
    """``split`` / ``review`` / ``none``."""
    reason: str = ""
    keep_id: str = ""
    move_id: str = ""
    new_name: str = ""
    move_films: tuple[int, ...] = ()
    move_names: frozenset[str] = frozenset()
    """只属于分出去那一位的写法 (比对键)."""
    move_sites: tuple[str, ...] = ()
    """分出去那一位的页面快照."""
    evidence: dict[str, object] = field(default_factory=dict)
    same_person: bool = False
    """按规则认定两个编号是同一人 (已有的待审行可以结掉)."""
    move_used_shown: bool = False
    """分出去那一位的官方署名用过原条目展示名 (才记成它的别名)."""
    drop_sites: tuple[str, ...] = ()
    """混页: 两边都不用它的名字、头像、编号."""
    drop_names: frozenset[str] = frozenset()
    """只有混页给过的写法 (比对键)."""


def year_marked_name(name: str, release: str | None) -> str:
    """同名的另一位: 名字后加最早作品年份 (``佐々木玲奈(2013)`` 的现有写法)."""
    return f"{name}({release[:4]})" if release and len(release) >= 4 else f"{name}(2)"


def _page_keys(page: SplitPage) -> set[str]:
    return {k for n in (page.name, *page.other_names) if n and (k := identity_key(n))}


def _page_groups(sites: Collection[str]) -> set[str]:
    return {source_group(s.split(":", 1)[0]) for s in sites}


def _officially_linked(films: Sequence[SplitFilm], heads: dict[str, Counter[str]], a: str, b: str) -> bool:
    """官方署名 ``甲（乙）`` 把两个编号的名字连在一起: 名字不同时括号里写着另一个编号的主名; 同名时主名是共用名、括号里另有名字."""
    shared = set(heads.get(a, ())) & set(heads.get(b, ()))
    for film in films:
        for pid, name in film.credits:
            keys = [k for part in credit_parts(name) if (k := identity_key(part))]
            if len(keys) < 2 or pid not in (a, b):
                continue
            if shared:
                if keys[0] in shared and set(keys[1:]) - shared:
                    return True
            elif set(keys[1:]) & set(heads.get(b if pid == a else a, ())):
                return True
    return False


def _mixed_pages(pages: Sequence[SplitPage], own: Sequence[set[str]], only: Sequence[set[str]]) -> list[SplitPage]:
    """主名是一边的、作品却全是另一边的页面. ``own``: 两边在库里的片 (番号); ``only``: 两边各自独有的写法.

    另一边的作品除库里的片外, 还认主名是那一边、且对得上那一边库里片子的已采用页的作品表 (对不上的页面不能替别的页作证)."""
    works = [set(nums) for nums in own]
    for page in pages:
        for side in (0, 1):
            if page.adopted and identity_key(page.name) in only[side] and page.films & own[side]:
                works[side] |= page.films
    found: list[SplitPage] = []
    for page in pages:
        for side in (0, 1):
            other = 1 - side
            if identity_key(page.name) in only[side] and not page.films & own[side] and page.films & works[other]:
                found.append(page)
    return found


def page_mark(site: str, payload: Mapping[str, object]) -> dict[str, object]:
    """认得出「同一张页」的记号: 站、页面自己的人物编号、网址路径 (镜像换域名不影响)、主名."""
    key, ids = identity_key_of(site), payload.get("provider_ids")
    number = normalize_id(key, ids.get(key)) if isinstance(ids, Mapping) else None
    url = urlsplit(str(payload.get("source_url") or ""))
    path = url.path.rstrip("/") + (f"?{url.query}" if url.query else "")
    return {"site": site, "id": number or "", "path": path, "name": identity_key(str(payload.get("name") or ""))}


def is_mixed_page(marks: Iterable[Mapping[str, object]], site: str, payload: Mapping[str, object]) -> bool:
    """这张页是不是拆分时认定的混页. 依次比编号、网址、主名, 两边都有的第一项定 (同站换了一张页照常采用)."""
    found = page_mark(site, payload)
    for mark in marks:
        if mark.get("site") != site:
            continue
        key = next((k for k in ("id", "path", "name") if mark.get(k) and found[k]), None)
        if key is not None and mark[key] == found[key]:
            return True
    return False


def plan_split(
    display_name: str,
    films: Sequence[SplitFilm],
    pages: Sequence[SplitPage],
    *,
    taken_names: Collection[str] = (),
    forced: bool = False,
) -> SplitPlan:
    """``taken_names``: 库里别的演员的展示名. ``forced``: 用户认定是两个人, 不要求独立证据 (其余限制照旧)."""
    by_id: dict[str, list[SplitFilm]] = {}
    everything = films
    films = [f for f in films if f.credits]
    for film in films:
        for pid in {pid for pid, _ in film.credits}:
            by_id.setdefault(pid, []).append(film)
    if len(by_id) < 2:
        return SplitPlan("none", "名下署名只有一个官方编号")
    both = [f.number for f in films if len({pid for pid, _ in f.credits}) > 1]
    if both:
        return SplitPlan("none", f"同一部片署了两个编号 ({'、'.join(both[:3])}): 官方重复登记")
    heads: dict[str, Counter[str]] = {}
    spellings: dict[str, set[str]] = {}
    for film in films:
        for pid, name in film.credits:
            parts = credit_parts(name)
            if parts:
                heads.setdefault(pid, Counter())[identity_key(parts[0])] += 1
                spellings.setdefault(pid, set()).update(k for p in parts if (k := identity_key(p)))
    shown = identity_key(display_name)
    ids = sorted(by_id, key=lambda i: (heads.get(i, Counter())[shown], len(by_id[i]), i), reverse=True)
    evidence: dict[str, object] = {"ids": {i: sorted(f.number for f in by_id[i]) for i in ids}}
    same_head = len(ids) == 2 and bool(set(heads.get(ids[0], ())) & set(heads.get(ids[1], ())))
    if len(ids) > 2:
        if any(set(heads.get(a, ())) & set(heads.get(b, ())) for a in ids for b in ids if a < b):
            return SplitPlan("review", "名下有三个以上官方编号, 其中有同名的", evidence=evidence)
        return SplitPlan("none", "三个以上编号、署名各不相同: 按改名处理", evidence=evidence)
    keep, move = ids
    keep_nums = {fold_number(f.number) for f in by_id[keep]}
    move_nums = {fold_number(f.number) for f in by_id[move]}
    generic = all(is_generic_name(n) for i in ids for n in (heads.get(i) or {}))
    listed_both = [
        p.site
        for p in pages
        if _page_keys(p) & spellings.get(keep, set()) and _page_keys(p) & spellings.get(move, set())
    ]
    official = {source_group("dmm")} if _officially_linked(films, heads, keep, move) else set[str]()
    names_apart = same_head or generic or len(_page_groups(listed_both) | official) < 2
    covering = [p.site for p in pages if p.films & keep_nums and p.films & move_nums]

    entries = {pid: sorted(p.site for p in pages if p.fanza == pid) for pid in ids}
    # 名字不同时, 主名就是展示名的已采用页说的是保留的这一位 (她没有作品表也算)
    shown_is_keep = not same_head and shown in spellings.get(keep, set())
    years = {
        keep: {
            p.birth_year
            for p in pages
            if p.birth_year
            and (
                p.fanza == keep
                or (p.films & keep_nums and not p.films & move_nums)
                or (
                    shown_is_keep
                    and p.adopted
                    and identity_key(p.name) == shown
                    and p.fanza != move
                    and not p.films & move_nums
                )
            )
        },
        move: {
            p.birth_year
            for p in pages
            if p.birth_year and (p.fanza == move or (p.films & move_nums and not p.films & keep_nums))
        },
    }
    two_entries = bool(entries[keep] and entries[move])
    far = bool(years[keep] and years[move]) and all(
        abs(a - b) >= BIRTHDAY_GAP_YEARS for a in years[keep] if a for b in years[move] if b
    )
    evidence |= {
        "entries": entries,
        "birth_years": {i: sorted(y for y in years[i] if y) for i in ids},
        "covering_pages": covering,
        "pages_listing_both": listed_both,
    }
    covering_groups = _page_groups(
        [
            p.site
            for p in pages
            if p.adopted and p.site in covering and p.site.split(":", 1)[0] not in NOT_OWN_PAGE_SITES
        ]
    )
    shared = set(heads.get(keep, ())) & set(heads.get(move, ()))
    namesake_years = {p.birth_year for p in pages if p.adopted and p.birth_year and identity_key(p.name) in shared}
    one_person = bool(covering_groups) and len(covering_groups | official) >= 2 and len(namesake_years) < 2
    if not forced and same_head and not two_entries and one_person:
        return SplitPlan(
            "none",
            "同名两个编号, 两个独立来源说是同一人 (本人页面作品表盖住两边 / 官方署名括号): 按规则不拆",
            keep_id=keep,
            move_id=move,
            evidence=evidence,
            same_person=True,
        )
    covered = bool(covering_groups)  # 一组说是同一人、别的证据说是两个人: 冲突转待审, 不替用户判
    apart = two_entries or (far and not same_head)
    if not forced and not (names_apart and not covered and apart):
        missing = []
        if not names_apart:
            missing.append(f"页面 {'、'.join(listed_both)} 同时写着两个名字")
        if covered:
            missing.append(f"页面 {'、'.join(covering)} 的作品表同时盖住两边")
        if not apart:
            missing.append(
                "同名两个编号只有生日年份不同, 生日不能单独定案"
                if far
                else "没有两个资料站条目各写一个编号, 生日也对不出差别"
            )
        # 只是改名 (名字不同、没有独立证据) 不报; 同名、或有独立证据说是两个人的才请人看
        action = "review" if same_head or two_entries or far else "none"
        return SplitPlan(action, "; ".join(missing), keep_id=keep, move_id=move, evidence=evidence)

    if any(f.locked for f in by_id[move]):
        return SplitPlan("review", "要移走的影片里有用户锁定演员名单的", keep_id=keep, move_id=move, evidence=evidence)
    move_films = tuple(sorted(f.metadata_id for f in by_id[move]))
    taken = {identity_key(n) for n in taken_names} | {shown}
    paren = Counter(
        part for f in by_id[move] for pid, name in f.credits if pid == move for part in credit_parts(name)[1:]
    )
    new_name = next((n for n, _ in paren.most_common() if identity_key(n) not in taken), "")
    if not new_name:
        mains = Counter(
            part for f in by_id[move] for pid, name in f.credits if pid == move for part in credit_parts(name)[:1]
        )
        base = next((n for n, _ in mains.most_common(1)), display_name)
        new_name = (
            base
            if identity_key(base) not in taken
            else year_marked_name(base, min((f.release for f in by_id[move] if f.release), default=None))
        )
        if identity_key(new_name) in taken:
            return SplitPlan(
                "review", "分出去的一位起不出不重名的展示名", keep_id=keep, move_id=move, evidence=evidence
            )

    mine: list[str] = []
    theirs_names: set[str] = set(spellings.get(keep, set()))
    mine_names: set[str] = set(spellings.get(move, set())) - theirs_names
    move_only = set(mine_names)
    keep_only = theirs_names - set(spellings.get(move, set()))
    lib = [set(keep_nums), set(move_nums)]
    for film in everything:
        if film.credits:
            continue
        theirs = {g for g, k in film.written if k in theirs_names}
        ours = {g for g, k in film.written if k in move_only}
        # 没有官方编号的片: 网上只署一边名字的算那一边的作品 (认混页用)
        for side, groups in enumerate((theirs, ours)):
            if groups and not (ours if side == 0 else theirs):
                lib[side].add(fold_number(film.number))
        # 至少两个独立来源组署分出去那一位、且多过署保留那一位的才搬
        if not film.locked and len(ours) >= 2 and len(ours) > len(theirs):
            move_films = tuple(sorted({*move_films, film.metadata_id}))
    mixed = _mixed_pages([p for p in pages if p.fanza not in ids], lib, (keep_only, move_only))
    drop_sites = {p.site for p in mixed}
    pages_used = [p for p in pages if p.site not in drop_sites]
    for p in pages_used:
        on_move = bool(p.films & move_nums)
        on_keep = bool(p.films & keep_nums)
        hers = (
            p.fanza == move
            if p.fanza in ids
            else (on_move and not on_keep) or (not on_keep and bool(_page_keys(p) & mine_names))
        )
        if hers:
            mine.append(p.site)
    mine_names |= {k for p in pages_used if p.site in mine for k in _page_keys(p)}
    mine_names -= {k for p in pages_used if p.site not in mine for k in _page_keys(p)} | theirs_names
    drop_names = {k for p in mixed for k in _page_keys(p)} - {k for p in pages_used for k in _page_keys(p)}
    drop_names -= theirs_names | move_only | {shown}
    return SplitPlan(
        "split",
        "两个官方编号: 没有两个来源的页面盖住两边, 并有证据说是两个人",
        keep_id=keep,
        move_id=move,
        new_name=new_name,
        move_films=move_films,
        move_names=frozenset(mine_names),
        move_sites=tuple(sorted(mine)),
        evidence=evidence,
        move_used_shown=shown in spellings.get(move, set()),
        drop_sites=tuple(sorted(drop_sites)),
        drop_names=frozenset(drop_names),
    )
