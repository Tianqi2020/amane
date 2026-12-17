"""重审测试的共用件."""

from __future__ import annotations

from typing import TYPE_CHECKING

from amane.config import HotSettings
from amane.db.models import TaskType
from amane.reviews.rejudge import service
from amane.reviews.rejudge.protocol import RejudgeContext, RejudgeKind, RejudgeOutcome, RejudgeScope
from amane.reviews.rejudge.registry import build_rejudger

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media.resource_store import ResourceStore

FORBIDDEN_TASKS = (TaskType.ORGANIZE, TaskType.NFO_FIELD_SYNC)


async def preview(
    repo: Repository, kind: RejudgeKind, hot: HotSettings | None = None, store: ResourceStore | None = None
) -> service.RejudgePreview:
    rejudger = build_rejudger(kind, repo, hot or HotSettings(), store)
    assert rejudger is not None
    return await service.preview(rejudger, RejudgeScope())


async def run(
    repo: Repository,
    kind: RejudgeKind,
    hot: HotSettings | None = None,
    *,
    ids: list[int] | None = None,
    rescrape_needed: bool = False,
    sync_nfo: bool = False,
    token: str | None = None,
    store: ResourceStore | None = None,
) -> service.RejudgeRunResult:
    hot = hot or HotSettings()
    rejudger = build_rejudger(kind, repo, hot, store)
    assert rejudger is not None
    ctx = RejudgeContext(repo=repo, hot=hot, task_id=None, sync_nfo=sync_nfo)
    return await service.run(rejudger, ctx, RejudgeScope(ids=ids), rescrape_needed=rescrape_needed, expect_token=token)


async def assert_no_forbidden_tasks(repo: Repository) -> None:
    """重审绝不产生整理 / NFO 同步任务 (任务表断言)."""
    assert await repo.list_tasks(task_types=list(FORBIDDEN_TASKS), limit=10) == []


def outcome_of(p: service.RejudgePreview, row_id: int) -> RejudgeOutcome:
    for outcome, samples in p.samples.items():
        if any(s.row_id == row_id for s in samples):
            return RejudgeOutcome(outcome)
    raise AssertionError(f"row {row_id} not in preview")
