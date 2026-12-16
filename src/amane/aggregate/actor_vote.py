"""(fork) 演员资料多源表决的补充规则 (``aggregate/actor_identity.py::vote_fields`` 之外).

- 少数来源冲突: 表决已经出了胜者, 但落败的取值与胜者差得太多 (生日差 >= 1 年, 身高差 >= 5 厘米), 记待审 (不改值), 供人核对.
- 单一来源改生日: 只有一个独立来源给了生日, 且与库里现有生日差 >= 1 年: 不覆盖, 转人工审 (台账 Q207); 与库里相符或库里没有则照常采用.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

from .actor_identity import FieldVote, Resolution, source_group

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
    """有胜者、但落败的取值差得太多的字段投票 (只生日与身高)."""
    out: list[FieldVote] = []
    for vote in resolution.votes.values():
        if vote.conflict or vote.winner is None:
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
    candidates = {**{k: tuple(v) for k, v in vote.candidates.items()}, current_birthday: ("库内现值",)}
    resolution.votes["birthday"] = replace(vote, winner=None, conflict=True, candidates=candidates, winner_site=None)
    return True
