"""本机弃置的视频在 115 上算哪个版本.

本机的多半是由原档转码来的. 按下面的次序定, 定不了就是「来源待定」, 由用户在「来源」页选:

1. 由本程序转码的 (``transcode_jobs``): 来源沿用转码前的原档; 原档是取回来的, 核实过没有也照取回时那样.
2. 从 115 取回来的: 来源沿用取回的那一份; SHA-1 没变的照取回时那样, 变了的是转码后的.
3. 115 上这个番号的原档只有一种来源, 且时长不矛盾: 由它转码来的.

转码后的另带版本号, 写在包名里: 本程序转的从 1 起 (``transcode_generation``); 从 115 取回、内容没变的沿用取回那份的; 其余为 0.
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
    from .records import JobPlan


@dataclass(frozen=True, slots=True)
class Provenance:
    folder: str
    """版本文件夹名; 空 = 来源不明的原版, 直接放番号文件夹."""
    version: str | None = None
    """来源名, 待定为空."""
    verified: bool = True
    generation: int | None = None
    """转码后的第几版; 原版为空."""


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

    generation = 0

    def settled(name: str | None, *, transcoded: bool, verified: bool) -> Provenance:
        number = generation if transcoded else None
        version = versions.named(name, transcoded=transcoded) if name is not None else None
        if version is not None:
            return Provenance(version.folder, version.name, verified, number)
        return Provenance(TRANSCODED_LABEL if transcoded else "", None, verified, number)

    mine = None
    fetched = [plan_of(job) for job in await repo.cloud115_done_jobs(match_key, Cloud115JobKind.FETCH)]
    if made := await repo.transcodes_made(match_key):
        present = {item.upper() for item in await sums()}
        ours = [job for job in made if job.output_sha1 in present]
        known = next((job for job in ours if job.version is not None), None)
        mine = known or next(iter(ours), None)
        if mine is not None and mine.id is not None:
            generation = await repo.transcode_generation(mine.id)
        if known is not None and known.version is not None:
            original = next((plan for plan in fetched if _holds(plan, known.source_sha1)), None)
            return settled(known.version, transcoded=True, verified=original is None or original.verified)
    if fetched:
        present = set(await sums())
        same = next((plan for plan in fetched if present & {item.sha1 for item in plan.files if item.sha1}), None)
        plan = same or fetched[0]
        if mine is None and same is not None:
            generation = next(  # 各段的版本号可能不同
                (f.generation for f in same.files if f.sha1 in present and f.generation is not None),
                same.generation,
            )
        return settled(plan.version, transcoded=same is None or plan.transcoded, verified=plan.verified)
    originals = [row for row in await repo.cloud115_film_originals(match_key) if row.version != SUBTITLE]
    names = {row.version for row in originals}
    if len(names) != 1:
        return settled(None, transcoded=True, verified=True)
    lengths = [row.duration_s for row in originals if row.duration_s and row.cd is None]
    if seconds is not None and lengths and not any(_matches(length, seconds, rule) for length in lengths):
        return settled(None, transcoded=True, verified=True)
    return settled(names.pop(), transcoded=True, verified=True)


def _holds(plan: JobPlan, sha1: str | None) -> bool:
    return sha1 is not None and any(item.sha1 is not None and item.sha1.upper() == sha1 for item in plan.files)


def _matches(expected_s: int, seconds: float, rule: DurationRule) -> bool:
    allowed = max(expected_s * rule.percent / 100, rule.minutes * 60)
    return abs(seconds - expected_s) <= allowed
