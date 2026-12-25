"""分类改名、合并后提交 NFO 同步任务 (受 ``facet_dedup.sync_nfo`` 控制)."""

from collections.abc import Collection, Mapping, Sequence

from ...config import ConfigManager
from ...db.models import FacetKind, TaskType
from ...db.repo_types import FacetChange, FacetRename
from ...db.repository import Repository
from ...handlers.models import NfoFieldSyncPayload
from ...handlers.nfo_field_sync import nfo_sync_payload


async def submit_nfo_sync(
    repo: Repository, config: ConfigManager, payloads: Sequence[NfoFieldSyncPayload | None]
) -> list[int]:
    """每份载荷提交一个 NFO 同步任务; 关了同步时什么也不提交. 返回任务 id."""
    if not config.hot.facet_dedup.sync_nfo:
        return []
    task_ids: list[int] = []
    for payload in payloads:
        if payload is None:
            continue
        task = await repo.create_task(TaskType.NFO_FIELD_SYNC, payload)
        assert task.id is not None
        task_ids.append(task.id)
    return task_ids


async def submit_delete_sync(
    repo: Repository, config: ConfigManager, kind: FacetKind, removed: Mapping[str, Collection[int]]
) -> list[int]:
    """(fork) 删分类后把它从受影响影片的 NFO 里删掉; ``removed``: 名字 -> 影片. 整批一个任务."""
    renames = [FacetRename(kind=kind, old=name, new="") for name in removed]
    films = sorted({film for ids in removed.values() for film in ids})
    return await submit_nfo_sync(repo, config, [nfo_sync_payload(renames, films)])


async def submit_change_sync(
    repo: Repository, config: ConfigManager, kind: FacetKind, change: FacetChange, *, reorganize: bool = False
) -> list[int]:
    """改名或合并后同步受影响影片的 NFO; NFO 里没有名字文本的分类 (用户标签) 不提交."""
    # 目录模板里没有影片类型标签的占位符, 标签改名不涉及整理.
    return await submit_nfo_sync(
        repo,
        config,
        [nfo_sync_payload(change.renames, change.metadata_ids, reorganize=reorganize and kind != FacetKind.TAG)],
    )
