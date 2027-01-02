"""(fork) 演员资料多源表决的补充规则 (``aggregate/actor_identity.py::vote_fields`` 之外).

- 少数来源冲突: 表决 (同档内按独立来源票数严格多) 已经出了胜者, 但落败的取值与胜者差得太多 (生日差 >= 1 年, 身高差 >= ``height_review_gap_cm`` 厘米 = 10),
  值照胜者取. (fork) 生日多数已定不进待审, 由 ``handlers/actor_scrape`` 记成已结案的 ``auto_majority`` 行 (候选与依据留着, 可改判); 身高差到门槛的进待审 (清单 B-18, Q587). 票数打平后按来源顺序定的字段 (``FieldVote.tiebreak``) 不算, 它们另记已结案的自动行.
- 库内现值对平票与单一来源改值的保护 (台账 Q207) 已并入 ``vote_fields(library=, stored=)``: 只有多源核对或人工审定采用的库内值 (``actor_basis``) 作为「库内」一票参与表决; 新值只有一个来源又与没核对过的库内生日差一年以上转冲突待审.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date

from ..enums import LIBRARY_SITE
from .actor_identity import (
    OFFICIAL_RANK_MAX,
    FieldVote,
    Resolution,
    SiteStatus,
    source_group,
    tier_rank,
)
from .birthday_slip import shifted_birthday

STORED_SITE = "库内现值"
"""待审行候选里代表「库内现值」的假站点名 (不是真来源: 重审计票时要跳过)."""
BIRTHDAY_GAP_DAYS = 365
HEIGHT_GAP_CM = 10
"""默认值; 实际由 ``actor_scraping.height_review_gap_cm`` 传入 (``minority_conflicts(height_gap=)``)."""


def _parse(day: str) -> date | None:
    try:
        return date.fromisoformat(day[:10])
    except ValueError:
        return None


def _far(field: str, a: object, b: object, *, year_only_exempt: bool = False, height_gap: int = HEIGHT_GAP_CM) -> bool:
    if field == "birthday" and isinstance(a, str) and isinstance(b, str):
        da, db = _parse(a), _parse(b)
        if year_only_exempt and da is not None and db is not None and (da.month, da.day) == (db.month, db.day):
            return False  # 只差年份且有官方档来源参与: 按「默认官方年份、另一年份存第二层」处理 (``apply_year_only_rule``), 不转待审
        return da is not None and db is not None and abs((da - db).days) >= BIRTHDAY_GAP_DAYS
    if field == "height" and isinstance(a, int) and isinstance(b, int):
        return abs(a - b) >= height_gap
    return False


def _has_official(vote: FieldVote, tiers: Mapping[str, str] | None) -> bool:
    """给出取值的来源里有没有官方档的站 (库内值不算); 没有时只差年份也照常按分档多数表决、少数差一年以上转审."""
    return any(
        tier_rank(tiers, site) <= OFFICIAL_RANK_MAX
        for sites in vote.candidates.values()
        for site in sites
        if site != LIBRARY_SITE
    )


def minority_conflicts(
    resolution: Resolution, tiers: Mapping[str, str] | None = None, height_gap: int = HEIGHT_GAP_CM
) -> list[FieldVote]:
    """表决有胜者 (不含平票后按顺序定的)、但落败的取值差得太多的字段投票 (只生日与身高).

    生日只差年份 (月日相同) 的取值, 只有官方档来源参与表决时才免审 (``tiers`` 为 ``None`` 按默认档次表); 否则照常按差距判."""
    out: list[FieldVote] = []
    for vote in resolution.votes.values():
        if vote.conflict or vote.winner is None or vote.tiebreak:
            continue
        if any(
            _far(
                vote.field,
                vote.winner,
                value if vote.field == "birthday" else _as_int(value),
                year_only_exempt=_has_official(vote, tiers),
                height_gap=height_gap,
            )
            for value, sites in vote.candidates.items()
            if any(s != LIBRARY_SITE for s in sites)  # 只有库内值给出的取值不是「少数来源」
        ):
            out.append(vote)
    return out


def heights_apart(candidates: Mapping[str, Sequence[str]], gap: int = HEIGHT_GAP_CM) -> bool:
    """(fork, Q587) 各来源给出的身高 (只有「库内」给的不算) 最大与最小差到 ``gap`` 厘米: 要人看 (清单 B-18), 程序不结案."""
    values = [
        number
        for value, sites in candidates.items()
        if (number := _as_int(value)) is not None and (not sites or any(s != LIBRARY_SITE for s in sites))
    ]
    return bool(values) and max(values) - min(values) >= gap


def _as_int(value: str) -> int | None:
    try:
        return int(value)
    except ValueError:
        return None


def outside_height_dissent(
    kept: object, raw: Mapping[str, object], resolution: Resolution, gap: int = HEIGHT_GAP_CM
) -> dict[str, list[str]]:
    """(fork, Q531) 采用了的页里与保留的身高差 ``gap`` 厘米以上、但没进计票的值 (只填空的来源): 身高 -> 站. 只用来记一行, 不改值."""
    found: dict[str, list[str]] = {}
    for site, meta in raw.items():
        if not isinstance(meta, Mapping) or resolution.status.get(site) is not SiteStatus.ACCEPTED:
            continue
        value = meta.get("height")
        if isinstance(kept, int) and isinstance(value, int) and abs(value - kept) >= gap:
            found.setdefault(str(value), []).append(site)
    return found


def still_opposed(
    field: str,
    kept: object,
    candidates: Mapping[str, Sequence[str]],
    raw: Mapping[str, object],
    resolution: Resolution,
) -> dict[str, list[str]]:
    """(fork) 待审行这次算不出冲突 (例如反对方的生日不参与计票) 时, 保留的值 ``kept`` 是不是仍被别的独立来源组反对.

    只看待审行 ``candidates`` 里列过、这次仍采用、快照现在仍写着原取值的站. 是: 返回新的候选 (取值 -> 站); 否: 空."""
    if kept is None:
        return {}
    mine = str(kept)
    precise = mine.removesuffix("-00").removesuffix("-00")  # 只到年 / 年月的值与同年 (月) 的完整日期不算反对
    found: dict[str, list[str]] = {}
    for listed, sites in candidates.items():
        for site in sites:
            meta = raw.get(site)
            if not isinstance(meta, Mapping) or resolution.status.get(site) is not SiteStatus.ACCEPTED:
                continue
            value = str(meta.get(field))
            if field == "birthday":  # (fork, Q538) 候选里是先挪过一天的值
                value = str(shifted_birthday(site, value))
            if value[:10] != listed[:10] or (site in resolution.birthday_demoted and field == "birthday"):
                continue
            found.setdefault(mine if value.startswith(precise) else listed, []).append(site)
    backing = {source_group(site) for site in found.get(mine, ())}
    if all(source_group(site) in backing for value, sites in found.items() if value != mine for site in sites):
        return {}
    found.setdefault(mine, []).append(LIBRARY_SITE)
    return found


def holds_level_figure(current: Mapping[str, object], raw: Mapping[str, object]) -> bool:
    """(fork) 库里某项身高三围与别的取值被一样多的独立来源组写着 (``actor_identity._keep_filled_ties`` 会留现值的情形). ``raw``: 站 -> 快照."""
    for field in ("height", "bust", "waist", "hip"):
        groups: dict[object, set[str]] = {}
        for site, meta in raw.items():
            if isinstance(meta, Mapping) and (value := meta.get(field)) not in (None, ""):
                groups.setdefault(value, set()).add(source_group(site))
        mine = len(groups.get(current.get(field), ()))
        if mine and mine == max(map(len, groups.values())) and sum(len(g) == mine for g in groups.values()) > 1:
            return True
    return False
