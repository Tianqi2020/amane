"""综合评分: 各来源十分制评分按评分人数加权, 再做贝叶斯修正. 纯函数, 不读库."""

from collections.abc import Mapping

from ..config.manager import RatingConfig, RatingMode
from ..enums import SiteName

_LOCAL_NFO = SiteName.LOCAL_NFO.value
_SCORE_MIN = 0.0
_SCORE_MAX = 10.0


def score_counts_from_raw(raw: Mapping[str, object]) -> dict[str, int | None]:
    """从各站 raw 快照取评分人数; 缺失、非整数与非正数一律为 None (旧快照没有该键)."""
    counts: dict[str, int | None] = {}
    for site, snapshot in raw.items():
        # 存量 raw 可能有非字典快照; 不能让一行坏数据中断全库重算.
        value = snapshot.get("score_count") if isinstance(snapshot, Mapping) else None
        counts[site] = valid_score_count(value)
    return counts


def valid_score_count(value: object) -> int | None:
    """(fork) 评分人数只认正整数 (布尔不算), 其它一律 None."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def compute_rating(
    scores: Mapping[str, float],
    counts: Mapping[str, int | None],
    cfg: RatingConfig,
    *,
    locked: bool,
) -> float | None:
    """综合评分 (十分制, 两位小数); 无评分返回 None.

    ``locked`` (用户锁定了评分) 或 ``priority`` 模式取 ``scores`` 首值. ``weighted`` 模式:

    - 各来源权重 v 为评分人数 (缺失或非正数按 ``assumed_votes``), 再按 ``max_votes_per_site`` 封顶;
    - R = Σ(v·s) / Σv, V = Σv, 结果 = (V·R + m·C) / (V + m), m 为 ``min_votes``, C 为 ``prior_mean``;
    - ``local_nfo`` 的评分是本程序写入 NFO 的综合分, 还有其它来源时不参与, 以免回灌; 只有它时采用它.
    """
    if not scores:
        return None
    if locked or cfg.mode is RatingMode.PRIORITY:
        return next(iter(scores.values()))

    sites = [site for site in scores if site != _LOCAL_NFO] or list(scores)
    weights = [_site_votes(counts.get(site), cfg) for site in sites]
    total_votes = sum(weights)
    average = sum(weight * scores[site] for weight, site in zip(weights, sites, strict=True)) / total_votes
    rating = (total_votes * average + cfg.min_votes * cfg.prior_mean) / (total_votes + cfg.min_votes)
    return round(min(max(rating, _SCORE_MIN), _SCORE_MAX), 2)


def _site_votes(count: int | None, cfg: RatingConfig) -> int:
    votes = count if count is not None and count > 0 else cfg.assumed_votes
    return min(votes, cfg.max_votes_per_site) if cfg.max_votes_per_site > 0 else votes
