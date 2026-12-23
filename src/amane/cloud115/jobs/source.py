"""本机弃置的视频在 115 上算哪个版本.

本机的多半是由原档转码来的. 按下面的次序定, 定不了就是「来源待定」, 由用户在「来源」页选:

1. 从 115 取回来的: 来源沿用取回的那一份; SHA-1 没变的照取回时那样, 变了的是转码后的.
2. 115 上这个番号的原档只有一种来源, 且时长不矛盾: 由它转码来的.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ...db.cloud115_models import Cloud115JobKind
from ..versions import SUBTITLE, TRANSCODED_LABEL
from .records import plan_of

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection

    from ...db.repository import Repository
    from ..repack.inspect import DurationRule
    from ..versions import Versions


@dataclass(frozen=True, slots=True)
class Provenance:
    folder: str
    """版本文件夹名; 空 = 来源不明的原版, 直接放番号文件夹."""
    version: str | None = None
    """来源名, 待定为空."""
    verified: bool = True


async def provenance(
    repo: Repository,
    versions: Versions,
    match_key: str,
    *,
    sums: Callable[[], Awaitable[Collection[str]]],
    seconds: float | None,
    rule: DurationRule,
) -> Provenance:
    """``sums``: 包里各文件的 SHA-1 (要打开包, 用得上时才取); ``seconds``: 视频时长."""

    def settled(name: str | None, *, transcoded: bool, verified: bool) -> Provenance:
        version = versions.named(name, transcoded=transcoded) if name is not None else None
        if version is not None:
            return Provenance(version.folder, version.name, verified)
        return Provenance(TRANSCODED_LABEL if transcoded else "", None, verified)

    fetched = [plan_of(job) for job in await repo.cloud115_done_jobs(match_key, Cloud115JobKind.FETCH)]
    if fetched:
        present = set(await sums())
        same = next((plan for plan in fetched if present & {item.sha1 for item in plan.files if item.sha1}), None)
        plan = same or fetched[0]
        return settled(plan.version, transcoded=same is None or plan.transcoded, verified=plan.verified)
    originals = [row for row in await repo.cloud115_film_originals(match_key) if row.version != SUBTITLE]
    names = {row.version for row in originals}
    if len(names) != 1:
        return settled(None, transcoded=True, verified=True)
    lengths = [row.duration_s for row in originals if row.duration_s and row.cd is None]
    if seconds is not None and lengths and not any(_matches(length, seconds, rule) for length in lengths):
        return settled(None, transcoded=True, verified=True)
    return settled(names.pop(), transcoded=True, verified=True)


def _matches(expected_s: int, seconds: float, rule: DurationRule) -> bool:
    allowed = max(expected_s * rule.percent / 100, rule.minutes * 60)
    return abs(seconds - expected_s) <= allowed
