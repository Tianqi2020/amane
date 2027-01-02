"""(fork) 演员生日与三围的来源冲突按规则定, 尽量不请人看.

- **生日**: 库里现值有两个以上独立来源组支持 (早一天的站、只有年份的占位按现行规则算同一值)、别的每个取值只有一组 -> 保留库内值;
  否则库里值没经过核对时, 把它当它记录的来源站的一票, 按现行五档来源与同档多数重投; 只能靠来源顺序分胜负的仍算平, 留给人看.
  库里值核对过 (多源或人工)、这次又凑不齐两组支持的, 不重投.
- **三围**: 同一页三项都在英寸范围的先换算成厘米; 按独立来源组多数, 平了按来源顺序. 各站本来就写得不一样, 不请人看.

用户定过的值 (手填、在待审里点过保留、撤销改动后还原的, ``user_decided``) 不由程序换掉.

纯函数, 不读库."""

from __future__ import annotations

import dataclasses
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from fractions import Fraction

from ..crawlers.actor import ActorMetadata
from .actor_basis import KIND_MANUAL, MANUAL_ORIGIN, basis_key, parse_basis
from .actor_identity import (
    BIRTHDAY_NEAR_DAYS,
    LIBRARY_SITE,
    NUMERIC_TOLERANCE,
    TIEBREAK_FIELDS,
    Evidence,
    FieldVote,
    LibraryValue,
    _year_gap,
    drop_lone_stash_box,
    second_source_tier,
    source_group,
    vote_fields,
)
from .actor_profile_fix import sane_profile
from .birthday_precision import date_precision
from .birthday_slip import EARLY_DAY_SITES, SHIFTED_SITES

MEASUREMENTS = ("bust", "waist", "hip")
SETTLED_FIELDS = ("birthday", *MEASUREMENTS)

_PLACEHOLDER_MONTH_DAYS = frozenset({"11-30", "01-01"})
"""只知道年份时各站常填的月日."""


@dataclass(frozen=True)
class Settled:
    winner: object
    winner_site: str
    """``LIBRARY_SITE`` = 保留库里现值."""
    reason: str


def user_decided(
    current: Mapping[str, object], field_sources: Mapping[str, str], restored: Mapping[str, Sequence[object]]
) -> dict[str, object]:
    """现值是用户定的字段 -> 现值: 来源记 ``manual``、依据是人工确认保留、或现值就是用户撤销改动后还原的那个."""
    out: dict[str, object] = {}
    for name, value in current.items():
        if value in (None, ""):
            continue
        basis = parse_basis(field_sources.get(basis_key(name)))
        if (
            (field_sources.get(name) or "").partition(":")[0] == MANUAL_ORIGIN
            or (basis is not None and basis[0] == KIND_MANUAL and basis[2] == str(value))
            or str(value) in {str(v) for v in restored.get(name, ())}
        ):
            out[name] = value
    return out


def _same_birthday(value: str, site: str, stored: str) -> bool:
    if value == stored:
        return True
    if not date_precision(value) or not date_precision(stored):
        return False
    year_only = (
        date_precision(value) != "day" or date_precision(stored) != "day" or value[5:] in _PLACEHOLDER_MONTH_DAYS
    )
    if year_only:
        return value[:4] == stored[:4]
    if site not in EARLY_DAY_SITES - SHIFTED_SITES:  # (fork, Q538) 传进来的 xslist 已挪过一天
        return False
    try:
        return date.fromisoformat(value) + timedelta(days=1) == date.fromisoformat(stored)
    except ValueError:
        return False


def library_birthday_unbacked(kept: str, given: Mapping[str, str], evidence: Mapping[str, Evidence]) -> bool:
    """(fork, Q526) 库里的生日只有只凭名字采用的页面写着, 而作品核对通过的页面写的是别的日期: 当初的多源核对已不成立
    (清单 R-43、B-15), 它不再算一票, 也不因为那些页面而保留."""
    proven = [(site, value) for site, value in given.items() if evidence.get(site) is Evidence.CONFIRMED]
    return bool(kept and proven) and not any(_same_birthday(value, site, kept) for site, value in proven)


def _birthday(
    metas: Mapping[str, ActorMetadata],
    evidence: Mapping[str, Evidence],
    stored: LibraryValue | None,
    order: Sequence[str],
    tiers: Mapping[str, str] | None,
    verified: bool,
) -> Settled | None:
    given = {site: str(m.birthday) for site, m in metas.items() if m.birthday}
    if not given:
        return None
    kept = str(stored.value) if stored is not None and stored.value else ""
    unbacked = library_birthday_unbacked(kept, given, evidence)  # (fork, Q526)
    verified = verified and not unbacked
    if kept and not unbacked:
        backing = {source_group(s) for s, v in given.items() if _same_birthday(v, s, kept)}
        others: dict[str, set[str]] = {}
        for site, value in given.items():
            if not _same_birthday(value, site, kept):
                others.setdefault(value, set()).add(source_group(site))
        if len(backing) >= 2 and all(len(groups) <= 1 for groups in others.values()):
            return Settled(
                kept, LIBRARY_SITE, f"库里的 {kept} 有 {len(backing)} 组独立来源支持, 别的取值各只有一组: 保留"
            )
    if verified:
        return None
    metas = dict(metas)
    if unbacked:  # (fork, Q526) 写着这个库值的只凭名字页面不参与重投, 库值本身也不算一票
        metas = {s: m for s, m in metas.items() if not (m.birthday and _same_birthday(str(m.birthday), s, kept))}
    origin = stored.origin.partition(":")[0] if stored is not None else ""
    if kept and not unbacked and origin and source_group(origin) not in {source_group(s) for s in given}:
        metas[origin] = ActorMetadata(name="", birthday=kept)  # 库里值是它记录的那个站的一票
    given = {site: str(m.birthday) for site, m in metas.items() if m.birthday}
    ranked = [s for s in order if s in given] + [s for s in given if s not in order]
    vote = vote_fields(
        metas,
        evidence,
        order=ranked,
        fields=["birthday"],
        tiebreak_fields=TIEBREAK_FIELDS,
        tiers=tiers,
    ).get("birthday")
    if vote is None or vote.conflict or vote.tiebreak == "priority":
        return None
    site = vote.winner_site or ""
    if kept and _same_birthday(str(vote.winner), site, kept):
        return Settled(kept, LIBRARY_SITE, f"按来源档次与独立来源多数重投仍是库里的 {kept}: 保留")
    backers = {  # (fork, 清单 B-16) 低档来源不算第二个独立来源
        source_group(s)
        for s, v in given.items()
        if v == str(vote.winner) and s != origin and second_source_tier(tiers, s)
    }
    if kept and len(backers) < 2 and (gap := _year_gap(vote.winner, kept)) is not None and gap >= BIRTHDAY_NEAR_DAYS:
        return None  # (用户 12-16) 单一来源给出差一年以上的新生日: 一律转人工
    return Settled(vote.winner, site, f"按来源档次与独立来源多数重投, 采用 {vote.winner} ({site})")


def _measurement(
    field: str,
    metas: Mapping[str, ActorMetadata],
    stored: LibraryValue | None,
    order: Sequence[str],
    verified: bool = False,
    filled: object = None,
) -> Settled | None:
    rank = {site: i for i, site in enumerate(order)}
    given = sorted(
        ((site, value) for site, m in metas.items() if (value := getattr(m, field)) is not None),
        key=lambda item: rank.get(item[0], len(rank)),
    )
    if not given:
        return None
    kept = stored.value if stored is not None else None
    origin = stored.origin.partition(":")[0] if stored is not None else ""
    # 核对过的库里值算一票 (它记录的来源这次又给了值时不另算)
    if verified and isinstance(kept, int) and source_group(origin) not in {source_group(s) for s, _ in given}:
        given.append((LIBRARY_SITE, kept))
    clusters: list[tuple[int, list[str]]] = []
    for site, value in given:
        for rep, sites in clusters:
            if abs(rep - value) <= NUMERIC_TOLERANCE[field]:
                sites.append(site)
                break
        else:
            clusters.append((value, [site]))
    score = [Fraction(0)] * len(clusters)
    for group in {source_group(site) for site, _ in given}:
        mine = [i for i, (_, sites) in enumerate(clusters) if any(source_group(s) == group for s in sites)]
        for i in mine:
            score[i] += Fraction(1, len(mine))
    # 聚类按来源顺序建, 同票取靠前的
    best = max(range(len(clusters)), key=lambda i: (score[i], -i))
    value, sites = clusters[best]
    if score.count(score[best]) > 1 and any(
        LIBRARY_SITE in members and score[i] == score[best] for i, (_, members) in enumerate(clusters)
    ):
        return None  # 和核对过的库里值打平: 保留原值, 留给人看
    if score.count(score[best]) > 1 and isinstance(filled, int):  # (fork) 分不出哪个错: 现值是打平的一方就不换
        for i, (rep, members) in enumerate(clusters):
            if score[i] == score[best] and abs(rep - filled) <= NUMERIC_TOLERANCE[field]:
                return Settled(filled, members[0], f"票数相同, 分不出哪个错, 留库里现值 {filled} ({members[0]})")
    how = "独立来源组多数" if score.count(score[best]) == 1 else "票数相同按来源顺序"
    if isinstance(kept, int) and abs(kept - value) <= NUMERIC_TOLERANCE[field]:
        return Settled(kept, LIBRARY_SITE, f"{how}取 {value}, 与库里的 {kept} 一致: 保留")
    return Settled(value, sites[0], f"{how}, 采用 {value} ({sites[0]})")


def settle_conflict(
    field: str,
    metas: Mapping[str, ActorMetadata],
    *,
    evidence: Mapping[str, Evidence],
    stored: LibraryValue | None,
    order: Sequence[str],
    tiers: Mapping[str, str] | None = None,
    verified: bool = False,
    decided: bool = False,
    filled: object = None,
) -> Settled | None:
    """``decided``: 库里现值是用户定的, 不换. ``filled`` (fork): 库里现值, 三围票数打平时它是其中一方就留着.
    ``metas`` 是本人的各站页面 (没采用的不给), ``stored`` 是库里现值, ``verified`` 表示它经过多源核对或人工审定;
    定不了返回 ``None`` (留给人看)."""
    metric = drop_lone_stash_box({site: sane_profile(meta) for site, meta in metas.items()})
    found: Settled | None = None
    if field == "birthday":
        found = _birthday(metric, evidence, stored, order, tiers, verified)
    elif field in MEASUREMENTS:
        found = _measurement(field, metric, stored, order, verified, filled)
    if found is None or stored is None or found.winner_site == LIBRARY_SITE:
        return found
    # 人工写入 / 确认 / 还原过的值不由程序改
    return None if decided or stored.origin.partition(":")[0] == MANUAL_ORIGIN else found


def settle_votes(
    votes: dict[str, FieldVote],
    metas: Mapping[str, ActorMetadata],
    *,
    evidence: Mapping[str, Evidence],
    stored: Mapping[str, LibraryValue],
    verified: Collection[str] = (),
    decided: Collection[str] = (),
    order: Sequence[str],
    tiers: Mapping[str, str] | None = None,
    filled: Mapping[str, object] | None = None,
) -> None:
    """把计票里还是冲突的生日 / 三围按 ``settle_conflict`` 定下 (原地改). 用户定过的字段 (``decided``, 传 ``user_decided``
    的结果时带现值) 胜者与现值不同的, 一律改回冲突: 保留现值、转待审, ``settled`` 写明新证据."""
    for name, vote in list(votes.items()):
        if not vote.conflict or name not in SETTLED_FIELDS:
            continue
        found = settle_conflict(
            name,
            metas,
            evidence=evidence,
            stored=stored.get(name),
            order=order,
            tiers=tiers,
            verified=name in verified,
            decided=name in decided,
            filled=(filled or {}).get(name),
        )
        if found is not None:
            votes[name] = dataclasses.replace(
                vote,
                winner=found.winner,
                conflict=False,
                single_source=False,
                winner_site=found.winner_site,
                groups=0,
                settled=found.reason,
            )
    values = decided if isinstance(decided, Mapping) else {n: stored[n].value for n in decided if n in stored}
    for name, value in values.items():
        vote = votes.get(name)
        if vote is None or vote.conflict or str(vote.winner) == str(value):
            continue
        votes[name] = _keep_decided(vote, value)


def _keep_decided(vote: FieldVote, value: object) -> FieldVote:
    candidates = dict(vote.candidates)
    kept = str(value)
    if LIBRARY_SITE not in candidates.get(kept, ()):
        candidates[kept] = (*candidates.get(kept, ()), LIBRARY_SITE)
    sites = "、".join(s for s in vote.candidates.get(str(vote.winner), ()) if s != LIBRARY_SITE) or vote.winner_site
    note = f"库里的 {kept} 是用户定的, 不自动改; 新证据: {sites} 给出 {vote.winner}"
    if vote.groups >= 2:
        note += f" ({vote.groups} 组独立来源一致)"
    return FieldVote(vote.field, None, True, candidates, settled=note)
