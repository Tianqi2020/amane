"""(fork) 一个演员条目混了两个人: 按官方女优编号 (DMM) 判能不能拆; 纯函数, 不读库.

自动拆要四条全部满足, 缺一条只进待审或不动:

1. 条目名下影片的署名里有两个官方编号 (三个以上转待审);
2. 两个编号的主名相同或都是通用名, 或者同时写着两个编号各自名字的页面来自不到两个独立来源组 (单一来源不采用);
3. 没有任何一个页面的作品表同时盖住两边的片;
4. 有独立证据说是两个人: 两个资料站条目各写着其中一个编号, 或两边各自对得上的页面生日年份差 ``BIRTHDAY_GAP_YEARS`` 年以上.

同名的两个编号, 本人页面 (不是按名字归页的站) 的作品表同时盖住两边、各页面的生日年份一致、又没有两个人的独立证据: 是同一人, 不拆也不提.
同一部片里两个编号都署了 (DMM 重复登记) 不算两个人. 只靠改名、重复登记凑出两个编号的不动也不报.
分出去的一位: 署名括号里有别的名字用那个名字; 否则署名主名与原条目不同且没人用就直接用, 同名或被占用时加年份.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field

from .actor_identity import fold_number, identity_key, source_group
from .actor_site_ids import credit_parts
from .name_keyed_pages import NOT_OWN_PAGE_SITES
from .name_strength import is_generic_name

__all__ = ["BIRTHDAY_GAP_YEARS", "SplitFilm", "SplitPage", "SplitPlan", "plan_split", "year_marked_name"]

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


@dataclass(frozen=True)
class SplitPage:
    site: str
    name: str
    other_names: tuple[str, ...] = ()
    fanza: str = ""
    films: frozenset[str] = frozenset()
    """作品番号 (``fold_number``)."""
    birth_year: int | None = None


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


def year_marked_name(name: str, release: str | None) -> str:
    """同名的另一位: 名字后加最早作品年份 (``佐々木玲奈(2013)`` 的现有写法)."""
    return f"{name}({release[:4]})" if release and len(release) >= 4 else f"{name}(2)"


def _page_keys(page: SplitPage) -> set[str]:
    return {k for n in (page.name, *page.other_names) if n and (k := identity_key(n))}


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
    listing_groups = {source_group(s.split(":", 1)[0]) for s in listed_both}
    names_apart = same_head or generic or len(listing_groups) < 2
    covering = [p.site for p in pages if p.films & keep_nums and p.films & move_nums]

    entries = {pid: sorted(p.site for p in pages if p.fanza == pid) for pid in ids}
    years = {
        keep: {
            p.birth_year
            for p in pages
            if p.birth_year and (p.fanza == keep or (p.films & keep_nums and not p.films & move_nums))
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
    own_covering = [s for s in covering if s.split(":", 1)[0] not in NOT_OWN_PAGE_SITES]
    one_birth_year = len({p.birth_year for p in pages if p.birth_year}) == 1
    if not forced and same_head and own_covering and one_birth_year and not (two_entries or far):
        return SplitPlan(
            "none",
            "同名两个编号, 本人页面作品表同时列着两边的片、生日一致: 同一人, 按规则不拆",
            keep_id=keep,
            move_id=move,
            evidence=evidence,
            same_person=True,
        )
    if not forced and not (names_apart and not covering and (two_entries or far)):
        missing = []
        if not names_apart:
            missing.append(f"页面 {'、'.join(listed_both)} 同时写着两个名字")
        if covering:
            missing.append(f"页面 {'、'.join(covering)} 的作品表同时盖住两边")
        if not (two_entries or far):
            missing.append("没有两个资料站条目各写一个编号, 生日也对不出差别")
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
    for p in pages:
        on_move = bool(p.films & move_nums)
        on_keep = bool(p.films & keep_nums)
        hers = (
            p.fanza == move
            if p.fanza in ids
            else (on_move and not on_keep) or (not on_keep and bool(_page_keys(p) & mine_names))
        )
        if hers:
            mine.append(p.site)
    mine_names |= {k for p in pages if p.site in mine for k in _page_keys(p)}
    mine_names -= {k for p in pages if p.site not in mine for k in _page_keys(p)} | theirs_names
    return SplitPlan(
        "split",
        "两个官方编号: 没有页面同时盖住两边, 并有独立证据说是两个人",
        keep_id=keep,
        move_id=move,
        new_name=new_name,
        move_films=move_films,
        move_names=frozenset(mine_names),
        move_sites=tuple(sorted(mine)),
        evidence=evidence,
    )
