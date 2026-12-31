"""演员刮削结束后给被「演员资料未刮削」挡住的影片补排整理.

影片刮削完后马上排整理, 这时演员还没刮, 整理被落盘前确认挡下; 演员刮削 (成功或失败都算) 结束后门槛可能已放行, 但没有别的
环节会再排整理, 所以在这里补: 找出挂着这个演员、还没整理过、上次整理因待审项被挡、而现在门槛已放行的影片, 给它们排整理.

补排的整理照常受 ``held_types`` 约束 (正式 / 开发版把 organize 搁置时只会进队列等人放行); 同一文件已有排队中的整理就不再排
(``enqueue_organize`` 去重). 只补开了自动整理的库; 用户手动点「重新整理已放行的片」时 (``requeue_organize_released``) 不限库.
"""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING

import structlog

from .models import OrganizePayload
from .unresolved import blocked_film_ids, enabled_kinds

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..db.models import MediaFile
    from ..db.repository import Repository

logger = structlog.get_logger()


async def _released_files(
    repo: Repository, hot: HotSettings, candidates: list[MediaFile]
) -> tuple[dict[int, list[int]], set[int]]:
    """候选里现在门槛已放行的文件: (库 id -> 文件 id 列表, 影片 id 集合)."""
    if not candidates:
        return {}, set()
    film_ids = sorted({f.metadata_id for f in candidates if f.metadata_id is not None})
    still_blocked = await blocked_film_ids(repo, film_ids, enabled_kinds(hot))
    by_library: dict[int, list[int]] = defaultdict(list)
    films: set[int] = set()
    for file in candidates:
        if file.id is None or file.metadata_id is None or file.metadata_id in still_blocked:
            continue
        by_library[file.library_id].append(file.id)
        films.add(file.metadata_id)
    return by_library, films


async def _enqueue_released(
    repo: Repository, hot: HotSettings, candidates: list[MediaFile], *, only_auto_organize: bool
) -> int:
    """候选里现在门槛已放行的文件按库排整理; 返回新排的文件数 (已被排队中的整理覆盖的不算)."""
    by_library, _ = await _released_files(repo, hot, candidates)
    queued = 0
    for library_id, file_ids in by_library.items():
        library = await repo.get_library(library_id)
        if library is None or (only_auto_organize and not library.auto_organize):
            continue
        results = await repo.enqueue_organize(
            OrganizePayload(library_id=library_id, media_file_ids=sorted(file_ids), skip_organized=True), priority=-1
        )
        queued += sum(len(task.payload.get("media_file_ids") or []) for task, reused in results if not reused)
    return queued


async def requeue_organize_for_actor(repo: Repository, hot: HotSettings, actor_id: int) -> int:
    """返回补排的文件数 (已被排队中的整理覆盖的不算新排)."""
    queued = await _enqueue_released(
        repo, hot, await repo.organize_candidates_of_actor(actor_id), only_auto_organize=True
    )
    if queued:
        logger.info("organize requeued after actor scrape", actor_id=actor_id, files=queued)
    return queued


async def requeue_organize_released(repo: Repository, hot: HotSettings, media_file_ids: set[int]) -> int:
    """只排 ``media_file_ids`` (预演里给用户看过的) 里现在仍符合条件的文件. 用户点「重新整理已放行的片」: 全库里上次整理被待审项挡下、没整理过、现在门槛已放行 (改了设置或人工放行) 的文件排整理.

    不看库的自动整理开关 (是用户手动发起的); 排进去的整理照常受 ``held_types`` 约束, 已排队的不重复排."""
    candidates = [f for f in await repo.organize_candidates_held() if f.id in media_file_ids]
    queued = await _enqueue_released(repo, hot, candidates, only_auto_organize=False)
    logger.info("organize requeued for released films", files=queued)
    return queued


async def count_organize_released(repo: Repository, hot: HotSettings) -> tuple[list[int], int]:
    """「重新整理已放行的片」会排哪些文件、涉及多少部片 (只数, 不排队; 已有排队中的整理没有扣除)."""
    by_library, films = await _released_files(repo, hot, await repo.organize_candidates_held())
    return sorted(i for ids in by_library.values() for i in ids), len(films)
