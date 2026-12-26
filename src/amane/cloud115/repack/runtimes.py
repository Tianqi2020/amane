"""一部片的标称片长: 先查片库, 片库里没有这部片时查本机的 r18.dev 数据."""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from ... import task_issues  # (fork)
from ...crawlers.parsing import without_leading_digits
from ...crawlers.r18dev import R18Repository
from ...db.cloud115_models import Cloud115OriginalProblem
from ..classify import match_key, same_film
from .inspect import Nominal, OriginalTrouble, check_duration, findings
from .records import contents_of

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from ...crawlers.r18dev import R18Database
    from ...db.repository import Repository
    from .inspect import DurationRule

logger = structlog.get_logger()


async def library_runtimes(repo: Repository, number: str) -> list[int]:
    """片库里这部片的标称片长 (分钟). 番号完全相同的优先; 没有时认只差系列代码的 (``same_film``)."""
    found = await repo.cloud115_runtimes(without_leading_digits(number))
    exact = [minutes for own, minutes in found if match_key(own) == match_key(number)]
    return exact or [minutes for own, minutes in found if same_film(own, number)]


class FilmRuntimes:
    def __init__(self, repo: Repository, mirror: Callable[[], R18Database | None]) -> None:
        """``mirror``: 本机的 r18.dev 数据库; 没设置时为空. 每次现取, 它会随设置重建."""
        self._repo = repo
        self._mirror = mirror

    async def __call__(self, number: str) -> Nominal:
        if own := await library_runtimes(self._repo, number):
            return Nominal(tuple(own))
        return Nominal(await self._mirrored(number), "r18.dev ")

    async def _mirrored(self, number: str) -> tuple[int, ...]:
        """只认番号写法相同的: 去掉系列代码后可能是别家同号的另一部片, 这里没有片库可以佐证."""
        database = self._mirror()
        if database is None:
            return ()
        try:
            async with database.session() as session:
                rows = await R18Repository(session).find_video_rows(number)
        except Exception as exc:  # 核对片长是附加的一项: 数据库没开不耽误打包
            task_issues.warn("打包前从 r18 查片长", number, exc)  # (fork)
            logger.warning("r18 runtime lookup failed", number=number, exc_info=True)
            return ()
        return tuple(sorted({int(minutes) for row in rows if (minutes := row.get("runtime_mins"))}))


async def recheck_durations(
    repo: Repository, runtimes: FilmRuntimes, rule: DurationRule, video_extensions: Collection[str]
) -> int:
    """已经换好、当时没有片长可比的, 现在查得到就补上核对, 返回补了几份. 对不上的只写进说明: 旧文件已经换掉.

    换好以后用户给新包填过番号的, 按那个番号查.
    """
    done = 0
    for row in await repo.cloud115_uncompared_originals():
        assert row.id is not None and row.number is not None
        if Cloud115OriginalProblem.DURATION_MISMATCH.value in row.accepted:
            continue
        pack = await repo.cloud115_file(row.remote_id) if row.remote_id is not None else None
        nominal = await runtimes((pack.manual_number if pack is not None else None) or row.number)
        try:
            compared = check_duration(findings(contents_of(row), video_extensions), nominal, (), rule)
        except OriginalTrouble as exc:
            if row.detail != exc.detail:
                await repo.cloud115_change_original(row.id, detail=exc.detail)
            continue
        if compared:
            await repo.cloud115_change_original(row.id, duration_checked=True, detail=None)
            done += 1
    return done
