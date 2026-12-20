"""(fork) 演员资料多源表决的补充规则 (``aggregate/actor_identity.py::vote_fields`` 之外).

- 少数来源冲突: 表决 (同档内按独立来源票数严格多) 已经出了胜者, 但落败的取值与胜者差得太多 (生日差 >= 1 年, 身高差 >= ``height_review_gap_cm`` 厘米 = 10),
  值照胜者取, (fork) 多数已定不进待审, 由 ``handlers/actor_scrape`` 记成已结案的 ``auto_majority`` 行 (候选与依据留着, 可改判). 票数打平后按来源顺序定的字段 (``FieldVote.tiebreak``) 不算, 它们另记已结案的自动行.
- 库内现值对平票与单一来源改值的保护 (台账 Q207) 已并入 ``vote_fields(library=, stored=)``: 只有多源核对或人工审定采用的库内值 (``actor_basis``) 作为「库内」一票参与表决; 新值只有一个来源又与没核对过的库内生日差一年以上转冲突待审.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date

from ..enums import LIBRARY_SITE
from .actor_identity import OFFICIAL_RANK_MAX, FieldVote, Resolution, tier_rank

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


def _as_int(value: str) -> int | None:
    try:
        return int(value)
    except ValueError:
        return None
