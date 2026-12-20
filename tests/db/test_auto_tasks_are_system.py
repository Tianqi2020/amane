"""定时 / 系统自动排的任务 (各 Auto 循环、启动补抓) 归当天「系统任务」组, 不进手动的「零散任务」组 (审核 S1)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from amane.config import HotSettings
from amane.db.models import TaskGroupKind, TaskType
from amane.downloads.auto import DownloadsAuto
from amane.handlers.actor_site_backfill import queue_avbase_credit_backfill, sync_new_profile_sites
from amane.javlibrary_sync.auto import JavlibrarySyncAuto
from amane.localized_names.auto import NameLocalizeAuto

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


def _config(**sections: Any) -> Any:
    return cast("Any", SimpleNamespace(hot=HotSettings.model_validate(sections)))


async def _assert_system(repo: Repository, task_type: TaskType) -> None:
    tasks = await repo.list_tasks(task_types=[task_type], limit=500)
    assert tasks, f"没有排出 {task_type}"
    for task in tasks:
        group = await repo.get_task_group(task.group_id or 0)
        assert group is not None and group.kind is TaskGroupKind.SYSTEM, f"{task_type} 落在 {group and group.kind}"


async def test_javlibrary_sync_auto_is_a_system_task(repo: Repository) -> None:
    auto = JavlibrarySyncAuto(repo, _config(javlibrary_sync={"enabled": True}))
    now = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
    assert await auto.tick(now) is None
    assert await auto.tick(now + timedelta(days=2)) is not None
    await _assert_system(repo, TaskType.JAVLIBRARY_SYNC)


async def test_downloads_auto_is_a_system_task(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    async def due(*_: object) -> list[int]:
        return [1]

    monkeypatch.setattr(repo, "download_jl_due", due)
    task_id, _ = await DownloadsAuto(repo, _config()).tick()
    assert task_id is not None
    await _assert_system(repo, TaskType.JAVLIBRARY_WANT)


async def test_name_localize_auto_is_a_system_task(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    auto = NameLocalizeAuto(repo, _config(name_zh={"enabled": True}))

    async def missing() -> bool:
        return True

    monkeypatch.setattr(auto, "has_missing", missing)
    assert await auto.tick() is not None
    await _assert_system(repo, TaskType.NAME_LOCALIZE)


async def test_startup_site_backfills_are_system_tasks(repo: Repository) -> None:
    """启动时的补抓 (bootstrap 在 ``as_system_origin`` 里调这两个函数) 排出的任务归系统组."""
    from amane.db.task_group_context import as_system_origin

    await repo.upsert_metadata(number="SYS-001", actors=["甲"])
    [actor] = await repo.get_actors_by_names(["甲"])
    actor.raw = {"avbase": {"name": "甲", "aliases": ["乙"]}}
    await repo.save_actor(actor)
    with as_system_origin():
        await sync_new_profile_sites(repo, HotSettings())
        await queue_avbase_credit_backfill(repo, HotSettings())
    await _assert_system(repo, TaskType.ACTOR_SCRAPE)


async def test_new_profile_site_backfill_from_the_retry_tick_is_a_system_task(repo: Repository) -> None:
    """运行中新启用的资料站, 重试调度的 tick 排出的存量补抓也归系统组 (审核 S-d)."""
    from amane.handlers.actor_retry import ActorRetryScheduler

    await repo.upsert_metadata(number="SYS-002", actors=["甲"])
    hot = HotSettings.model_validate(
        {"actor_scraping": {"auto_scrape": True, "profile_sites": ["minnano", "av_league"]}}
    )
    await ActorRetryScheduler(repo, lambda: hot).tick()
    await _assert_system(repo, TaskType.ACTOR_SCRAPE)
