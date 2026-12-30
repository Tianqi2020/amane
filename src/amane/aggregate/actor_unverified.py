"""(fork) 页面主名不是这个演员、本身又没有作品证据的站点页面 (演员资料来源的 ``UNVERIFIED`` / ``SUSPECT`` 待审), 只按已存数据定:
没有证据的怀疑不请人看, 不采用并记下依据, 来了新证据 (快照、作品表、核对通过的页面变了) 重算时自然改判.

按顺序, 前一条定了就不看后面:

1. 页面快照已不在, 或页面现在核对通过 / 判了不是她: 撤回 (由调用方处理).
2. 编号链: 她别的核对通过的页面给出的「这个站的人物编号」就是这一页 -> 是她.
   (fork) 例外: 页面的名字和她对不上、生日也和核对通过页面两个来源组写的那一天对不上 (``other_owner_birthday``) -> 是别人的页面.
3. 作品表: 页面作品表和她别的核对通过页面的作品表有相同番号 (或同一天发售、标题相近) -> 是她. 通用短名要 2 部;
   页面上根本没列她的名字时要 ``MIN_UNNAMED`` 部 (与 ``actor_identity`` 的跨站作品号放行同一门槛).
   合集 (很多演员的资料页都列着的片, ``shared``) 不计数; 计数不足 ``MIN_CORROBORATED`` 部时另要一条旁证 (和她别的已采用页面
   合计够这么多部, 或生日一致), 没有的留待审, 经这条路认的页面不用来撤别人的外部编号.
   和两个以上来源组的已采用页面都有 ``MIN_CORROBORATED`` 部相同的直接认 (按罗马字归页的站也认).
   按罗马字归页的站 (``NAME_KEYED_SITES``) 一页可能混几个人, 它的作品表与编号不当这类证据.
   (和库里影片重合的页面在 ``actor_identity.assess_film_overlap`` 就已核对通过.)
4. 页面作品表盖得住她的出道时间, 和库里及核对通过的页面一部都不同, 能比的片不少于 ``MIN_COMPARABLE`` 部 -> 没有证据是她, 依据写明比了几部.
   零重合本身不算冲突 (用户 12-21): 判「不是同一人」只按官方出演者名单的冲突比例 (``actor_identity``).
5. 都没有 -> 没有证据能证明是她.

纯函数, 不读库."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import unicodedata
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum

from ..crawlers.actor import ActorMetadata
from ..parsing.alias_clean import clean_actor_aliases
from ..utils.jp_variants import to_standard
from ..utils.name_key import match_key
from .actor_dup import normalize_id
from .actor_identity import (
    BODY_HELD,
    PAGE_ID_OWNER,
    PAGE_MIXED,
    RIVAL_PAGE,
    Assessment,
    Evidence,
    FilmRefs,
    Resolution,
    SiteStatus,
    _dated_title_matches,
    backed_birthdays,
    build_film_refs,
    fold_number,
    identity_key,
    is_namesake_page,
    is_other_birthday,
    snapshot_fingerprint,
    source_group,
)
from .birthday_precision import PlaceholderTable
from .identity import norm_person_name
from .name_strength import is_generic_name
from .page_claims import own_page_ids

MIN_COMPARABLE = 3
"""页面和她的已知作品一部都不同时, 能比的片至少这么多部, 依据里才写比了几部 (1~2 部说明不了什么)."""

MIN_UNNAMED = 3
"""页面上没有一个名字是她的展示名时, 经作品表认人至少要几部相同."""

MIN_CORROBORATED = 3
"""作品表相同的不到这么多部时, 要另一条旁证才认."""

COMPILATION_ACTORS = 8
"""一部片被这么多位演员的资料页列着就当合集, 不作身份依据."""

NAME_KEYED_SITES = frozenset({"javdatabase"})
"""页面按名字的罗马字归在一起的站."""

NO_EVIDENCE = "auto_no_evidence"
AUTO_UNVERIFIED = frozenset({NO_EVIDENCE})
"""这类来源待审由程序结案时的 ``resolution``."""


class ChainKind(StrEnum):
    PAGE_ID = "page_id"
    FILMS = "films"


GENERIC_CHAIN = "generic_chain"
"""(Q277) 身份记录 detail 的键 (值是页面主名): 页面只凭作品表链挂在通用展示名下、认不得 (``unbacked_generic_chain``)."""


@dataclass(frozen=True)
class Proof:
    kind: ChainKind
    reason: str
    common: int = 0
    weak: bool = False
    """作品相同的太少、又没有旁证: 不采用, 留待审."""
    thin: bool = False
    """认得下, 但相同的不到 ``MIN_CORROBORATED`` 部: 不用来撤别人的外部编号."""
    generic: bool = False
    """(Q277) 作品表链够数, 但按 ``unbacked_generic_chain`` 认不得: 页面带来的别名要撤 (``GENERIC_CHAIN``)."""


def _films(page: ActorMetadata) -> set[str]:
    return {fold_number(n) for n in page.film_numbers if n}


def _written_names(page: ActorMetadata) -> set[str]:
    """页面写着的名字; 括注、连写的 (``菜々葉(愛羽なな)``) 拆开的每一段也算."""
    written = [n for n in (page.name, page.current_name, *page.aliases) if n]
    return {identity_key(part) for n in written for part in (n, *clean_actor_aliases(n))}


def other_owner_birthday(
    meta: ActorMetadata,
    display_name: str,
    adopted: Iterable[ActorMetadata],
    days: Iterable[str],
) -> str | None:
    """(fork) 靠编号链认的页面其实是别人的: 页面的主名、现名、别名没有一个是她的展示名或她已认页面 (``adopted``) 写过的名字,
    且页面生日与 ``days`` (``backed_birthdays``) 里的某一天是两个生日. 返回对不上的那一天, 否则 ``None``."""
    hers = {identity_key(display_name or "")}.union(*(_written_names(page) for page in adopted))
    if not meta.birthday or _written_names(meta) & (hers - {""}):
        return None
    return next((day for day in days if is_other_birthday(meta.birthday, day)), None)


def _kana_folded(keys: Iterable[str]) -> set[str]:
    """片假名 / 平假名、异体字归一: ``ナオミ`` 与 ``なおみ`` 是同一个名字的两种写法. 带括号后缀的不归一 (归一会去掉括号, ``かな(熟女)``
    就成了 ``かな``); 归一后为空的 (没有汉字、假名、拉丁字母) 不算名字."""
    folded = (
        k if "(" in unicodedata.normalize("NFKC", k) else match_key(norm_person_name(to_standard(k))) for k in keys
    )
    return {k for k in folded if k}


def unbacked_generic_chain(
    meta: ActorMetadata,
    display_name: str,
    numbers: Collection[str],
    others: Iterable[ActorMetadata],
) -> bool:
    """(Q277) 只凭作品表链认不得的页面: 她的展示名是通用名, 页面主名不是别的已认页面 (``others``) 写过的任何名字, 页面与库里她的影片
    (``numbers``) 零重合, 生日也没有对上的 —— 页面列着展示名多半只是另一个同样叫过这个名字的人."""
    if not is_generic_name(display_name) or _films(meta) & set(numbers):
        return False
    others = list(others)
    hers = _kana_folded({identity_key(display_name)}.union(*(_written_names(page) for page in others)))
    mains = _kana_folded(identity_key(n) for n in (meta.name, meta.current_name) if n)
    return not mains & hers and not (meta.birthday and any(m.birthday == meta.birthday for m in others))


def chain_evidence(
    site: str,
    meta: ActorMetadata,
    verified: Mapping[str, ActorMetadata],
    refs: FilmRefs,
    display_name: str,
    *,
    adopted: Mapping[str, ActorMetadata] | None = None,
    shared: Collection[str] = (),
) -> Proof | None:
    """经她别的核对通过的页面 (``verified``: 站 -> 快照) 证明 ``meta`` 这一页就是她 (规则 2、3).
    ``adopted`` 是她已采用的页面 (含核对通过的), ``shared`` 是合集番号."""
    proof = _chain_proof(site, meta, verified, refs, display_name, adopted=adopted, shared=shared)
    if proof is not None and proof.kind is ChainKind.FILMS and not proof.weak:  # (Q277)
        others = [m for s, m in {**(adopted or {}), **verified}.items() if s != site]
        if unbacked_generic_chain(meta, display_name, refs.numbers, others):
            return dataclasses.replace(proof, weak=True, generic=True)
    return proof


def _chain_proof(
    site: str,
    meta: ActorMetadata,
    verified: Mapping[str, ActorMetadata],
    refs: FilmRefs,
    display_name: str,
    *,
    adopted: Mapping[str, ActorMetadata] | None,
    shared: Collection[str],
) -> Proof | None:
    accepted = {s: m for s, m in {**(adopted or {}), **verified}.items() if s != site and s not in NAME_KEYED_SITES}
    listed = _films(meta) - refs.unproven
    numbers = listed - set(shared)
    backing = {s: hit for s, m in accepted.items() if len(hit := numbers & _films(m)) >= MIN_CORROBORATED}
    if len({source_group(s) for s in backing}) >= 2:
        hit = set().union(*backing.values())
        return Proof(
            ChainKind.FILMS,
            f"页面作品表和两个以上来源组的已采用页面 ({'、'.join(sorted(backing))}) 各有 {MIN_CORROBORATED} 部以上相同",
            len(hit),
        )
    if site in NAME_KEYED_SITES:
        return None
    others = {s: m for s, m in verified.items() if s != site and s not in NAME_KEYED_SITES}
    own = own_page_ids(site, meta)
    for other, page in sorted(others.items()):
        for key, value in own.items():
            if normalize_id(key, page.provider_ids.get(key)) == value:
                return Proof(ChainKind.PAGE_ID, f"核对通过的 {other} 页面给出的人物编号 ({key}) 就是这一页")
    need = 2 if is_generic_name(meta.name or "") or is_generic_name(display_name) else 1
    listed_names = {identity_key(n) for n in (meta.name, meta.current_name, *meta.aliases) if n}
    if identity_key(display_name) not in listed_names:
        need = MIN_UNNAMED
    hits: set[str] = set()
    all_hits: set[str] = set()
    by_site: list[str] = []
    for other, page in sorted(others.items()):
        same = numbers & _films(page)
        all_hits |= listed & _films(page)
        dated = _dated_title_matches(
            meta,
            build_film_refs(("", [title], day) for title, day in page.film_dates.items()),
        )
        all_hits |= set(dated)
        if same or dated:
            hits |= same or set(dated)
            by_site.append(other)
    if len(all_hits) < need:
        return None
    sample = "、".join(sorted(hits)[:3])
    reason = f"页面作品表和她核对通过的页面 ({'、'.join(by_site)}) 有 {len(hits)} 部相同 ({sample})"
    if len(hits) >= MIN_CORROBORATED:
        return Proof(ChainKind.FILMS, reason, len(hits))
    total = numbers & set().union(*(_films(m) for m in accepted.values()))
    same_birthday = bool(meta.birthday) and any(m.birthday == meta.birthday for m in accepted.values())
    if len(hits) >= need and (len(total) >= MIN_CORROBORATED or same_birthday):
        return Proof(ChainKind.FILMS, reason, len(hits), thin=True)
    return Proof(ChainKind.FILMS, reason, len(hits), weak=True)


def comparable_films(meta: ActorMetadata, verified: Mapping[str, ActorMetadata], refs: FilmRefs) -> int:
    """页面作品表盖得住她出道时间时, 能和它比的她的已知作品部数 (库里影片加核对通过页面的作品); 盖不住返回 0."""
    if not (meta.film_numbers or meta.film_dates):
        return 0
    first = refs.dates[0] if refs.dates else None
    if not (meta.films_complete or (meta.films_oldest and first and meta.films_oldest < first)):
        return 0
    known = set(refs.numbers)
    for page in verified.values():
        known |= {fold_number(n) for n in page.film_numbers if n}
    return len(known)


def not_adopted(
    meta: ActorMetadata, verified: Mapping[str, ActorMetadata], refs: FilmRefs, why: str
) -> tuple[str, str]:
    """编号链与作品表都证明不了的页面: ``(resolution, 依据)`` (规则 4、5). ``why`` 是原来没采用的理由."""
    compared = comparable_films(meta, verified, refs)
    numbers = {fold_number(n) for n in meta.film_numbers if n}
    theirs = set(refs.numbers)
    for page in verified.values():
        theirs |= {fold_number(n) for n in page.film_numbers if n}
    if common := len(numbers & theirs):
        return NO_EVIDENCE, f"不采用: 页面作品表和库里及核对通过页面有 {common} 部相同, 还不足以认定是她. {why}"
    if compared >= MIN_COMPARABLE:
        return (
            NO_EVIDENCE,
            f"没有证据是她, 不采用: 页面作品表盖得住她的出道时间, 和库里及核对通过页面的 {compared} 部作品一部都不同. {why}",
        )
    return NO_EVIDENCE, f"没有证据能证明是她, 不采用. {why}"


def closing_reason(
    meta: ActorMetadata,
    verified: Mapping[str, ActorMetadata],
    refs: FilmRefs,
    why: str,
    detail: Mapping[str, object],
) -> tuple[str, str]:
    """来源待审结案的 ``(resolution, 依据)``: 合并审核未结、判给对方的共有页 (``RIVAL_PAGE``) 照实写「共有页归对方」, 别的按 ``not_adopted``."""
    if detail.get(RIVAL_PAGE):
        return NO_EVIDENCE, f"共有页归对方, 等合并审核结案, 这一页先不采用. {why}"
    return not_adopted(meta, verified, refs, why)


def rules_out(meta: ActorMetadata, verified: Mapping[str, ActorMetadata], refs: FilmRefs) -> bool:
    """页面作品表盖得住她的出道时间, 和库里及核对通过页面的作品一部都不同 (``not_adopted`` 的这一条依据)."""
    theirs = set(refs.numbers)
    for page in verified.values():
        theirs |= {fold_number(n) for n in page.film_numbers if n}
    numbers = {fold_number(n) for n in meta.film_numbers if n}
    return not numbers & theirs and comparable_films(meta, verified, refs) >= MIN_COMPARABLE


def evidence_digest(meta: ActorMetadata, verified: Mapping[str, ActorMetadata], refs: FilmRefs) -> str:
    """结案时依据的指纹: 页面快照与作品表、核对通过页面的作品表、库里影片. 任一变了, 结案行按新的结论改写."""
    payload = [
        snapshot_fingerprint(meta),
        sorted({fold_number(n) for n in meta.film_numbers if n}),
        {s: sorted({fold_number(n) for n in m.film_numbers if n}) for s, m in sorted(verified.items())},
        sorted(refs.numbers),
    ]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()[:16]


def verified_pages(res: Resolution, present: Mapping[str, ActorMetadata]) -> dict[str, ActorMetadata]:
    """本次作品核对通过 (且没混别人作品) 的页面."""
    return {
        site: meta
        for site, meta in present.items()
        if (a := res.assessments.get(site)) is not None
        and a.evidence is Evidence.CONFIRMED
        and not a.detail.get(PAGE_MIXED)
        and res.status.get(site) in (None, SiteStatus.ACCEPTED)
    }


def _demote_generic_releases(
    res: Resolution,
    present: Mapping[str, ActorMetadata],
    refs: FilmRefs | Mapping[str, FilmRefs],
    display_name: str,
) -> None:
    """(Q277) 靠跨站作品号重合放行 (``detail.cross_site_with``) 的页面同样只是「作品表和别的页面重合」: 按 ``unbacked_generic_chain``
    认不得的退回没有证据, 记 ``GENERIC_CHAIN``. 旁证只看直接核对通过 (不是放行来的) 的页面与主名就是展示名的页面."""
    own = identity_key(display_name or "")
    released = {s for s, a in res.assessments.items() if a.detail.get("cross_site_with")}
    backing = {s: m for s, m in verified_pages(res, present).items() if s not in released}
    for site, meta in present.items():
        kept = res.assessments[site].evidence is not Evidence.FOREIGN and site not in res.status
        if kept and meta.name and identity_key(meta.name) == own:
            backing[site] = meta
    for site in sorted(released):
        a = res.assessments[site]
        if a.evidence is not Evidence.CONFIRMED or site in res.status:
            continue
        others = [m for s, m in backing.items() if s != site]
        site_refs = refs if isinstance(refs, FilmRefs) else refs.get(site, FilmRefs())
        if others and unbacked_generic_chain(present[site], display_name, site_refs.numbers, others):
            res.assessments[site] = dataclasses.replace(
                a,
                evidence=Evidence.NONE,
                reason=f"{a.reason}; 但展示名是通用名, 页面主名别的页面没写过、与库里影片零重合、生日对不上: 不认",
                detail={**a.detail, "chain_weak": True, GENERIC_CHAIN: present[site].name},
            )


def apply_chain(
    res: Resolution,
    present: Mapping[str, ActorMetadata],
    refs: FilmRefs | Mapping[str, FilmRefs],
    display_name: str,
    shared: Collection[str] = (),
    placeholders: PlaceholderTable | None = None,
) -> None:
    """页面主名不是展示名、没有作品证据的页面, 经直接核对通过的页面能证明是她的, 记为作品核对通过 (只认直接核对通过的一层, 不层层传递)."""
    _demote_generic_releases(res, present, refs, display_name)  # (Q277) 先撤, 它们不能替别的页面作证
    verified = verified_pages(res, present)
    own = identity_key(display_name or "")
    adopted = dict(verified)
    for site, meta in present.items():  # 主名就是她、没被排除的页面
        kept = res.assessments[site].evidence is not Evidence.FOREIGN and site not in res.status
        if kept and meta.name and identity_key(meta.name) == own:
            adopted[site] = meta
    if not adopted:
        return

    def is_placeholder_day(site: str, day: str) -> bool:
        return placeholders is not None and placeholders.demote(site, day) != day

    days = backed_birthdays(verified, is_placeholder_day)
    settled = days if len(days) == 1 else []  # (fork) 两个不同的日期都达到两组: 不判
    for site, meta in present.items():
        a: Assessment = res.assessments[site]
        if a.evidence is not Evidence.NONE or a.counter or site in res.status:
            continue
        if meta.name and identity_key(meta.name) == own and not is_generic_name(meta.name):
            continue
        if not a.common and is_namesake_page(meta.name, display_name):
            continue  # 主名带区分同名者的后缀、又不沾库里影片: 同名的另一位, 不经别的页面认
        site_refs = refs if isinstance(refs, FilmRefs) else refs.get(site, FilmRefs())
        proof = chain_evidence(site, meta, verified, site_refs, display_name, adopted=adopted, shared=shared)
        owner_day = (  # (fork) 只否决编号链: 作品表认的不看名字与生日
            other_owner_birthday(meta, display_name, adopted.values(), settled)
            if proof is not None
            and proof.kind is ChainKind.PAGE_ID
            and meta.birthday
            and not is_placeholder_day(site, meta.birthday)
            else None
        )
        if owner_day is not None and proof is not None:
            res.assessments[site] = dataclasses.replace(
                a,
                evidence=Evidence.FOREIGN,
                reason=(
                    f"{proof.reason}, 但页面「{meta.name}」生日 {meta.birthday}, 名字里没有她的任何名字,"
                    f" 生日也和核对通过页面写的 {owner_day} 对不上: 是另一个人的页面"
                ),
                detail={**a.detail, PAGE_ID_OWNER: True},
            )
        elif proof is not None and proof.weak:  # 不采用, 记下来: 结案那一步跳过它, 留给人看
            mark = {GENERIC_CHAIN: meta.name} if proof.generic else {}
            res.assessments[site] = dataclasses.replace(a, detail={**a.detail, "chain_weak": True, **mark})
        elif proof is not None:
            res.assessments[site] = dataclasses.replace(
                a,
                evidence=Evidence.CONFIRMED,
                common=max(a.common, proof.common),
                reason=proof.reason,
                counter=False,
                detail={
                    **{k: v for k, v in a.detail.items() if k != GENERIC_CHAIN},
                    "chain": str(proof.kind),
                    **({"chain_thin": True} if proof.thin else {}),
                },
            )


def settle_unadopted(
    res: Resolution,
    present: Mapping[str, ActorMetadata],
    refs: FilmRefs | Mapping[str, FilmRefs],
) -> None:
    """没采用、本来要记来源待审的页面 (``HELD`` / 性别未知放行 / 疑似错人) 按规则结案, 写进 ``res.closures``."""
    verified = verified_pages(res, present)
    sites = {*res.unvouched_sites, *res.unchecked_sites}
    sites |= {site for site, status in res.status.items() if status is SiteStatus.SUSPECT}
    for site in sorted(sites):
        meta = present.get(site)
        detail = res.assessments[site].detail if site in res.assessments else {}
        if meta is None or detail.get("chain_weak") or detail.get(PAGE_MIXED):
            continue  # 作品有重合但不够认定、或混了别人作品的页面: 留给人看
        site_refs = refs if isinstance(refs, FilmRefs) else refs.get(site, FilmRefs())
        others = {s: m for s, m in verified.items() if s != site}
        if detail.get(BODY_HELD) and not rules_out(meta, others, site_refs):
            continue  # 身体冲突转待审的页: 作品表排除不了她的才留给人看
        resolution, reason = closing_reason(meta, others, site_refs, res.reasons.get(site, ""), detail)
        res.closures[site] = (resolution, reason, evidence_digest(meta, others, site_refs))
