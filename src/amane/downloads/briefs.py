"""下载请求的摘要 (卡片 / 列表 / 详情页共用): 一次查完请求、追踪项、链接与片库现状."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from ..api.models.downloads import DownloadBrief
from ..db.models import TaskStatus, TaskType
from ..db.repos.downloads import STATUS_ACTIVE
from ..forum.codes import number_key
from .states import describe

if TYPE_CHECKING:
    from collections.abc import Iterable

    from ..api.models.downloads import DownloadKind, DownloadStatus, JlWantState
    from ..config import ForumConfig
    from ..db.repos import DownloadRow, LibraryInfo
    from ..db.repository import Repository
    from .states import DownloadView


async def forum_task_running(repo: Repository) -> bool:
    return bool(
        await repo.find_tasks(statuses=(TaskStatus.QUEUED, TaskStatus.RUNNING), task_types=[TaskType.FORUM_SEARCH])
    )


def to_brief(row: DownloadRow, view: DownloadView | None) -> DownloadBrief:
    active = row.status == STATUS_ACTIVE
    return DownloadBrief(
        status=cast("DownloadStatus", row.status),
        kind=cast("DownloadKind", row.kind),
        state=view.state.value if active and view is not None else None,
        phase=view.phase.value if active and view is not None else None,
        link_count=view.link_count if view is not None else 0,
        has_subtitle_file=view.has_subtitle_file if view is not None else False,
        best_quality=view.best_quality if view is not None else None,
        target_met=view.target_met if view is not None else False,
        next_search_at=view.next_search_at if view is not None else None,
        last_searched_at=view.last_searched_at if view is not None else None,
        jl_state=cast("JlWantState", row.jl_state),
        jl_error=row.jl_error,
        jl_next_at=row.jl_next_at,
    )


async def build_briefs(
    repo: Repository,
    numbers: Iterable[str],
    cfg: ForumConfig,
    *,
    library: dict[str, LibraryInfo] | None = None,
    now: datetime | None = None,
) -> tuple[dict[str, DownloadBrief], dict[str, LibraryInfo]]:
    """这些番号的下载摘要 (有请求的才有) 与片库现状 (弃置 / 有视频)."""
    keys = sorted({number_key(n) for n in numbers})
    now = now or datetime.now(UTC)
    library = library if library is not None else await repo.download_library_info(keys)
    requests = await repo.download_get_many(keys)
    active = [n for n, r in requests.items() if r.status == STATUS_ACTIVE]
    tracking = await repo.forum_tracking_get_many(active) if active else {}
    facts = await repo.forum_link_facts(active) if active else {}
    running = await forum_task_running(repo) if active else False
    briefs: dict[str, DownloadBrief] = {}
    for number, row in requests.items():
        view = (
            describe(row, tracking.get(number), facts.get(number, []), cfg, now=now, forum_running=running)
            if row.status == STATUS_ACTIVE
            else None
        )
        briefs[number] = to_brief(row, view)
    return briefs, library
