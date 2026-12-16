"""(fork) 演员资料多源表决的补充规则 (``aggregate/actor_identity.py::vote_fields`` 之外).

- 少数来源冲突: 表决 (按独立来源票数严格多) 已经出了胜者, 但落败的取值与胜者差得太多 (生日差 >= 1 年, 身高差 >= 5 厘米), 记待审 (值照胜者取),
  供人核对. 票数打平后按来源顺序定的字段 (``FieldVote.tiebreak``) 不算, 它们另记已结案的自动行.
- 身体数据同票 (``settle_ties_against_stored``): 库内现值是平票的一方就保留库内值; 库内有值但不是任何一方, 转冲突待审 (不改值); 库内为空才按来源顺序.
- 单一来源改生日: 只有一个独立来源给了生日, 且与库里现有生日差 >= 1 年: 不覆盖, 转人工审 (台账 Q207); 与库里相符或库里没有则照常采用.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import date

from .actor_identity import NUMERIC_TOLERANCE, FieldVote, Resolution, source_group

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
            for value in vote.candidates
        ):
            out.append(vote)
    return out


def _as_int(value: str) -> int | None:
    try:
        return int(value)
    except ValueError:
        return None


def guard_single_source_birthday(resolution: Resolution, current_birthday: str | None) -> bool:
    """单一独立来源的生日与库里现值差 >= 1 年: 把这票改成冲突 (保留库内值并记待审). 返回是否改了."""
    vote = resolution.votes.get("birthday")
    if vote is None or vote.conflict or not current_birthday:
        return False
    groups = {source_group(s) for sites in vote.candidates.values() for s in sites}
    if len(groups) != 1 or not _far("birthday", vote.winner, current_birthday):
        return False
    candidates = _with_stored(vote.candidates, current_birthday)
    resolution.votes["birthday"] = replace(vote, winner=None, conflict=True, candidates=candidates, winner_site=None)
    return True


def _with_stored(candidates: Mapping[str, Sequence[str]], key: str) -> dict[str, tuple[str, ...]]:
    """候选里加上「库内现值」假站点; 库内值已经是某个候选的取值时与它的真来源并列, 不覆盖."""
    out = {k: tuple(v) for k, v in candidates.items()}
    out[key] = (*out.get(key, ()), STORED_SITE)
    return out


def settle_tie_vote(
    name: str, vote: FieldVote, current_value: int | None, stored_source: str | None = None
) -> FieldVote:
    """一个同票 (``tiebreak`` 非空) 的身体数据字段对照库内现值: 现值在容差内等于其中一方, 胜者改成库内现值 (``tiebreak="stored"``, 不改值,
    ``winner_site`` 沿用库内原有来源 ``stored_source``, 不记成同票一方的站); 库内有值但不是任何一方, 转冲突 (候选里加「库内现值」, 不改值);
    库内为空保持按来源顺序取的胜者."""
    if not vote.tiebreak or current_value is None:
        return vote
    tolerance = NUMERIC_TOLERANCE[name]
    side = next(
        (
            v
            for v in (vote.tied or vote.candidates)
            if (n := _as_int(v)) is not None and abs(n - current_value) <= tolerance
        ),
        None,
    )
    if side is not None:
        return replace(vote, winner=current_value, winner_site=stored_source, tiebreak="stored")
    candidates = _with_stored(vote.candidates, str(current_value))
    return replace(vote, winner=None, conflict=True, candidates=candidates, winner_site=None, tiebreak="")


def settle_ties_against_stored(
    resolution: Resolution, stored: Mapping[str, int | None], stored_sources: Mapping[str, str] | None = None
) -> None:
    """``resolution`` 里所有同票字段按 ``settle_tie_vote`` 对照库内现值 (``stored_sources`` 即 ``Actor.field_sources``)."""
    for name, vote in list(resolution.votes.items()):
        resolution.votes[name] = settle_tie_vote(name, vote, stored.get(name), (stored_sources or {}).get(name))
