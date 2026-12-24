"""(fork) 演员生日与三围的来源冲突按规则定, 尽量不请人看.

- **生日**: 库里现值有两个以上独立来源组支持 (早一天的站、只有年份的占位按现行规则算同一值)、别的每个取值只有一组 -> 保留库内值;
  否则库里值没经过核对时, 把它当它记录的来源站的一票, 按现行五档来源与同档多数重投; 只能靠来源顺序分胜负的仍算平, 留给人看.
  库里值核对过 (多源或人工)、这次又凑不齐两组支持的, 不重投.
- **三围**: 同一页三项都在英寸范围的先换算成厘米; 按独立来源组多数, 平了按来源顺序. 各站本来就写得不一样, 不请人看.

纯函数, 不读库."""

from __future__ import annotations

import dataclasses
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from fractions import Fraction

from ..crawlers.actor import ActorMetadata
from .actor_basis import MANUAL_ORIGIN
from .actor_identity import (
    LIBRARY_SITE,
    NUMERIC_TOLERANCE,
    TIEBREAK_FIELDS,
    Evidence,
    FieldVote,
    LibraryValue,
    source_group,
    vote_fields,
)
from .birthday_precision import date_precision

MEASUREMENTS = ("bust", "waist", "hip")
SETTLED_FIELDS = ("birthday", *MEASUREMENTS)

_INCH_MAX = {"bust": 50, "waist": 40, "hip": 50}
"""三项同时不超过这些值的是英寸 (厘米的三围不会这么小)."""

_EARLY_DAY_SITES = frozenset({"javdatabase", "javstash", "stashdb"})
"""生日常早一天的站 (只往后取一天)."""

_PLACEHOLDER_MONTH_DAYS = frozenset({"11-30", "01-01"})
"""只知道年份时各站常填的月日."""


def to_metric(meta: ActorMetadata) -> ActorMetadata:
    """三项三围同时在英寸范围时换成厘米 (只用于比对与取值, 不改库里的快照)."""
    values = {name: getattr(meta, name) for name in MEASUREMENTS}
    if any(v is None or v > _INCH_MAX[name] for name, v in values.items()):
        return meta
    return meta.model_copy(update={name: round(v * 2.54) for name, v in values.items()})


@dataclass(frozen=True)
class Settled:
    winner: object
    winner_site: str
    """``LIBRARY_SITE`` = 保留库里现值."""
    reason: str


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
    if site not in _EARLY_DAY_SITES:
        return False
    try:
        return date.fromisoformat(value) + timedelta(days=1) == date.fromisoformat(stored)
    except ValueError:
        return False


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
    if kept:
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
    origin = stored.origin.partition(":")[0] if stored is not None else ""
    if kept and origin and source_group(origin) not in {source_group(s) for s in given}:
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
    return Settled(vote.winner, site, f"按来源档次与独立来源多数重投, 采用 {vote.winner} ({site})")


def _measurement(
    field: str, metas: Mapping[str, ActorMetadata], stored: LibraryValue | None, order: Sequence[str]
) -> Settled | None:
    rank = {site: i for i, site in enumerate(order)}
    given = sorted(
        ((site, value) for site, m in metas.items() if (value := getattr(m, field)) is not None),
        key=lambda item: rank.get(item[0], len(rank)),
    )
    if not given:
        return None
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
    how = "独立来源组多数" if score.count(score[best]) == 1 else "票数相同按来源顺序"
    kept = stored.value if stored is not None else None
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
) -> Settled | None:
    """``metas`` 是本人的各站页面 (没采用的不给), ``stored`` 是库里现值, ``verified`` 表示它经过多源核对或人工审定;
    定不了返回 ``None`` (留给人看)."""
    metric = {site: to_metric(meta) for site, meta in metas.items()}
    found: Settled | None = None
    if field == "birthday":
        found = _birthday(metric, evidence, stored, order, tiers, verified)
    elif field in MEASUREMENTS:
        found = _measurement(field, metric, stored, order)
    if found is None or stored is None or found.winner_site == LIBRARY_SITE:
        return found
    # 人工写入的值不由程序改
    return None if stored.origin.partition(":")[0] == MANUAL_ORIGIN else found


def settle_votes(
    votes: dict[str, FieldVote],
    metas: Mapping[str, ActorMetadata],
    *,
    evidence: Mapping[str, Evidence],
    stored: Mapping[str, LibraryValue],
    verified: Collection[str] = (),
    order: Sequence[str],
    tiers: Mapping[str, str] | None = None,
) -> None:
    """把计票里还是冲突的生日 / 三围按 ``settle_conflict`` 定下 (原地改)."""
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
