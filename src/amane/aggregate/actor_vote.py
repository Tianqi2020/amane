"""(fork) 演员资料多源表决的补充规则 (``aggregate/actor_identity.py::vote_fields`` 之外).

- 少数来源冲突: 表决 (按独立来源票数严格多) 已经出了胜者, 但落败的取值与胜者差得太多 (生日差 >= 1 年, 身高差 >= 5 厘米), 记待审 (值照胜者取),
  供人核对. 票数打平后按来源顺序定的字段 (``FieldVote.tiebreak``) 不算, 它们另记已结案的自动行.
- 库内现值对平票与单一来源改值的保护 (台账 Q207) 已并入 ``vote_fields(library=, stored=)``: 只有多源核对或人工审定采用的库内值 (``actor_basis``) 作为「库内」一票参与表决; 新值只有一个来源又与没核对过的库内生日差一年以上转冲突待审.
"""

from __future__ import annotations

from datetime import date

from ..enums import LIBRARY_SITE
from .actor_identity import FieldVote, Resolution

STORED_SITE = "库内现值"
"""待审行候选里代表「库内现值」的假站点名 (不是真来源: 重审计票时要跳过)."""
BIRTHDAY_GAP_DAYS = 365
HEIGHT_GAP_CM = 5


def _parse(day: str) -> date | None:
    try:
        return date.fromisoformat(day[:10])
    except ValueError:
        return None


def _far(field: str, a: object, b: object) -> bool:
    if field == "birthday" and isinstance(a, str) and isinstance(b, str):
        da, db = _parse(a), _parse(b)
        if da is not None and db is not None and (da.month, da.day) == (db.month, db.day):
            return False  # 只差年份: 按「默认官方年份、另一年份存第二层」处理 (``apply_year_only_rule``), 不再转待审
        return da is not None and db is not None and abs((da - db).days) >= BIRTHDAY_GAP_DAYS
    if field == "height" and isinstance(a, int) and isinstance(b, int):
        return abs(a - b) >= HEIGHT_GAP_CM
    return False


def minority_conflicts(resolution: Resolution) -> list[FieldVote]:
    """表决有胜者 (不含平票后按顺序定的)、但落败的取值差得太多的字段投票 (只生日与身高)."""
    out: list[FieldVote] = []
    for vote in resolution.votes.values():
        if vote.conflict or vote.winner is None or vote.tiebreak:
            continue
        if any(
            _far(vote.field, vote.winner, value if vote.field == "birthday" else _as_int(value))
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
