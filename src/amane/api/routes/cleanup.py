"""清理清单的只读接口: 面板读取清单, 提交扫描与删除仍走任务接口."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query

from ...db.models import Task, TaskStatus, TaskType
from ...library import (
    TRASH_DIRNAME,
    CleanupInventory,
    FootprintNotice,
    ImageTrashListing,
    InventoryEntryKind,
    InventoryNode,
    InventorySource,
    InventoryStore,
    RestoreOutcome,
    TrashBatch,
    TrashBatchKind,
    build_footprint,
    find_inventory_node,
    inventory_tree,
    list_image_trash,
    purge_batches,
    purge_expired,
    restore_from_trash,
    scan_trash,
    trash_usage,  # (fork)
)
from ...utils.threads import path_is_dir
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.cleanup import (
    ImageTrashRestoreRequest,
    ImageTrashRestoreResponse,
    ImageTrashSummaryResponse,  # (fork)
    InventoryNodePage,
    InventoryNodeResponse,
    InventorySummaryResponse,
    SelectionNoticeResponse,
    SelectionRequest,
    SelectionSummaryResponse,
    TrashPurgeRequest,
    TrashPurgeResponse,
    TrashSummaryResponse,
)
from ..support.queued_held import queued_held  # (fork)

if TYPE_CHECKING:
    from ...db.repository import Repository

logger = structlog.get_logger()
router = APIRouter(prefix="/libraries", tags=["cleanup"])

_SCAN_STATUSES = (TaskStatus.QUEUED, TaskStatus.RUNNING)
# 单页子节点数. 一次下钻最多这么多条, 面板滚到底再取下一页.
NODE_PAGE_SIZE = 200
MAX_NODE_PAGE_SIZE = 1000
# 回收目录展开的复用窗口: 晚于它的请求重新遍历, 面板因此看得到刚删完的样子.
TRASH_REUSE_WINDOW = timedelta(seconds=2)


def _relative(inventory: CleanupInventory, path: Path) -> str:
    """库内给相对路径 (库根为空串), 库外给绝对路径.

    一律用 ``as_posix``: 面板按 `/` 做分量匹配, 而 Windows 的原生分隔符是反斜杠.
    """
    if path == inventory.root:
        return ""
    if not path.is_relative_to(inventory.root):
        return path.as_posix()
    return path.relative_to(inventory.root).as_posix()


def _to_response(
    inventory: CleanupInventory, node: InventoryNode, *, children: bool, noise: bool
) -> InventoryNodeResponse:
    return InventoryNodeResponse(
        path=_relative(inventory, node.path),
        name=node.name,
        kind=InventoryEntryKind.DIR
        if node.is_dir
        else (InventoryEntryKind.SYMLINK if node.is_symlink else InventoryEntryKind.FILE),
        reason=node.reason,
        size=node.size,
        hardlink=node.hardlink,
        entry_count=node.entry_count,
        entry_bytes=node.entry_bytes,
        will_be_empty=node.will_be_empty,
        noise=node.noise,
        # 折叠时子节点会被过滤掉, 因此可展开与否按过滤后的集合算: 否则面板会给出一个展开后为空的行.
        has_children=any(noise or not child.noise for child in node.children),
        children=[_to_response(inventory, child, children=False, noise=noise) for child in node.children]
        if children
        else None,
    )


def _inventory_by_id(store: InventoryStore, library_id: int, inventory_id: str | None) -> CleanupInventory:
    """按标识取清单. 已执行的清单在面板侧等同于不存在 — 它按设计无法再执行."""
    inventory = store.get(inventory_id) if inventory_id else store.latest(library_id, InventorySource.RULES)
    if inventory is None or inventory.executed or inventory.library_id != library_id:
        raise HTTPException(status_code=404, detail="No cleanup inventory")
    return inventory


def _page(
    inventory: CleanupInventory, node: InventoryNode, *, offset: int, limit: int, noise: bool
) -> InventoryNodePage:
    """按页给出子节点. ``noise=False`` 时折叠系统与同步工具的产物 (用户可展开查看)."""
    children = [child for child in node.children if noise or not child.noise]
    return InventoryNodePage(
        path=_relative(inventory, node.path),
        items=[
            _to_response(inventory, child, children=False, noise=noise) for child in children[offset : offset + limit]
        ],
        total=len(children),
        offset=offset,
        limit=limit,
        entry_count=node.entry_count,
        entry_bytes=node.entry_bytes,
    )


async def _scan_state(repo: Repository, library_id: int) -> tuple[list[Task], str | None]:
    """该库排队或运行中的扫描任务, 以及最近一次扫描的失败原因 (面板据此给出可见的错误)."""
    running = await repo.list_tasks(statuses=_SCAN_STATUSES, task_types=(TaskType.SCAN_INVALID,), limit=50)
    mine = [task for task in running if task.payload.get("library_id") == library_id]
    recent = await repo.list_tasks(task_types=(TaskType.SCAN_INVALID,), limit=50)
    for task in recent:
        if task.payload.get("library_id") != library_id:
            continue
        if task.status is TaskStatus.FAILED:
            return mine, task.error or "扫描失败"
        return mine, None
    return mine, None


@router.get("/{library_id}/cleanup/inventory")
async def get_cleanup_inventory(
    library_id: int, repo: RepoDep, runtime: RuntimeDep, config: ConfigDep
) -> InventorySummaryResponse:  # (fork)
    """面板的入口: 有清单给状态与范围, 无清单只给 ``exists=False``; 节点经 ``/inventory/nodes`` 另取.

    遍历设置与当前库配置不一致的清单按不存在处理: 面板只渲染代表整库的规则来源清单,
    否则一次不递归或带自定义匹配模式的扫描会被当成整库可以清理.
    """
    running, last_error = await _scan_state(repo, library_id)
    library = await repo.get_library(library_id)
    if library is None:
        raise HTTPException(status_code=404, detail="Library not found")
    inventory = runtime.inventory_store.latest(library_id, InventorySource.RULES)
    if inventory is None or inventory.recursive != library.recursive or inventory.patterns != tuple(library.patterns):
        return InventorySummaryResponse(
            exists=False,
            scan_running=bool(running),
            scan_held=queued_held(running, runtime, config),  # (fork)
            last_scan_error=last_error,
        )

    return InventorySummaryResponse(
        exists=True,
        inventory_id=inventory.inventory_id,
        created_at=inventory.created_at,
        scope_path=_relative(inventory, inventory.scope_path) if inventory.scope_path is not None else None,
        truncated=inventory.truncated,
        dropped=inventory.dropped,
        skipped_dirs=inventory.skipped_dirs,
        skipped_files=inventory.skipped_files,
        blocked_dirs=inventory.blocked.unexplained,
        scan_running=bool(running),
        scan_held=queued_held(running, runtime, config),  # (fork)
        last_scan_error=last_error,
    )


@router.get("/{library_id}/cleanup/inventory/nodes")
async def get_cleanup_inventory_nodes(
    library_id: int,
    runtime: RuntimeDep,
    path: Annotated[str, Query(description="节点路径: 库内相对库根, 库外为绝对路径; 空串取根")] = "",
    inventory_id: Annotated[str | None, Query(description="指定清单; 缺省用规则来源的最新一份")] = None,
    offset: Annotated[int, Query(ge=0, description="从第几个子节点开始")] = 0,
    limit: Annotated[int, Query(ge=1, le=MAX_NODE_PAGE_SIZE, description="本页最多返回多少个子节点")] = NODE_PAGE_SIZE,
    noise: Annotated[bool, Query(description="是否列出系统与同步工具的产物")] = False,
) -> InventoryNodePage:
    """展开某个节点的一页子节点. 库可能有上万条候选, 因此不整份下发."""
    inventory = _inventory_by_id(runtime.inventory_store, library_id, inventory_id)
    node = find_inventory_node(inventory_tree(inventory), _resolve(inventory, path))
    if node is None:
        raise HTTPException(status_code=404, detail=f"Inventory node not found: {path}")
    return _page(inventory, node, offset=offset, limit=limit, noise=noise)


def _resolve(inventory: CleanupInventory, raw: str) -> Path:
    if not raw:
        return inventory.root
    candidate = Path(raw)
    return candidate if candidate.is_absolute() else inventory.root / candidate


@router.get("/{library_id}/cleanup/trash")
async def get_cleanup_trash(library_id: int, repo: RepoDep, runtime: RuntimeDep) -> TrashSummaryResponse:
    """展开回收目录的历史内容: 产出回收目录来源的清单, 前端拿到要展开的目录再按页读.

    展开本身是只读遍历, 但代价随回收目录大小增长, 而同一个打开动作可能重复发请求 (渲染两次 / 重连):
    窗口内已有的一份直接复用, 免得重走整棵树并往存放里堆用不到的清单.
    """
    library = await repo.get_library(library_id)
    if library is None:
        raise HTTPException(status_code=404, detail="Library not found")
    library_root = Path(library.path)
    trash_dir = library_root / TRASH_DIRNAME
    if not await path_is_dir(trash_dir):  # (fork) NAS 慢时不卡事件循环
        return TrashSummaryResponse(exists=False)

    inventory = runtime.inventory_store.latest(library_id, InventorySource.TRASH, max_age=TRASH_REUSE_WINDOW)
    if inventory is None:
        inventory = await scan_trash(trash_dir, library_id=library_id, library_root=library_root)
        if not inventory.entries:
            return TrashSummaryResponse(exists=False)
        runtime.inventory_store.put(inventory)

    return TrashSummaryResponse(
        exists=True,
        inventory_id=inventory.inventory_id,
        path=_relative(inventory, trash_dir),
        truncated=inventory.truncated,
        dropped=inventory.dropped,
    )


def _notices(inventory: CleanupInventory, notices: Sequence[FootprintNotice]) -> list[SelectionNoticeResponse]:
    """提示里的路径与清单节点同一约定: 库内相对库根, 库外保留绝对路径."""
    return [
        SelectionNoticeResponse(
            kind=notice.kind,
            path=_relative(inventory, notice.path) if notice.path is not None else None,
            count=notice.count,
            detail=notice.detail,
        )
        for notice in notices
    ]


@router.post("/{library_id}/cleanup/selection")
async def expand_cleanup_selection(
    library_id: int,
    req: SelectionRequest,
    repo: RepoDep,
    runtime: RuntimeDep,
    config: ConfigDep,
) -> SelectionSummaryResponse:
    """由选中项展开显式来源清单: 文件表与详情页的删除入口据此预览. 只读, 不改磁盘与索引."""
    library = await repo.get_library(library_id)
    if library is None:
        raise HTTPException(status_code=404, detail="Library not found")
    items = await repo.list_media_files(ids=req.media_file_ids, limit=None)
    if any(item.library_id != library_id for item in items):
        raise HTTPException(status_code=422, detail="media_file_ids 含其它库的文件")
    if len(items) != len(set(req.media_file_ids)):
        raise HTTPException(status_code=422, detail="media_file_ids 含不存在的文件")

    metadata_ids = [item.metadata_id for item in items if item.metadata_id is not None]
    metas = {meta.id: meta for meta in await repo.get_metadata_by_ids(metadata_ids) if meta.id is not None}
    outcome = await build_footprint(
        library=library,
        items=items,
        indexed=await repo.list_media_files(library_id=library_id, limit=None),
        metas=metas,
        include_work_dir=req.include_work_dir,
        media_extensions=config.hot.watcher.media_extensions,
        actor_genders=await repo.get_films_actor_genders(list(metas.values())),
    )
    if not outcome.inventory.entries:
        return SelectionSummaryResponse(exists=False, notices=_notices(outcome.inventory, outcome.notices))
    runtime.inventory_store.put(outcome.inventory)
    return SelectionSummaryResponse(
        exists=True,
        inventory_id=outcome.inventory.inventory_id,
        notices=_notices(outcome.inventory, outcome.notices),
        truncated=outcome.inventory.truncated,
        dropped=outcome.inventory.dropped,
    )


async def _library_root(repo: Repository, library_id: int) -> Path:
    library = await repo.get_library(library_id)
    if library is None:
        raise HTTPException(status_code=404, detail="Library not found")
    root = Path(library.path)
    if not await path_is_dir(root):
        raise HTTPException(status_code=404, detail=f"Library root not found: {library.path}")
    return root


@router.get("/{library_id}/image-trash")
async def get_image_trash(library_id: int, repo: RepoDep) -> ImageTrashListing:
    """列出回收目录里带批次清单的旧图片, 批次按时间倒序; 无清单的历史内容不列出, 归清理面板处置."""
    return await list_image_trash(await _library_root(repo, library_id))


@router.get("/{library_id}/image-trash/summary")
async def get_image_trash_summary(library_id: int, repo: RepoDep) -> ImageTrashSummaryResponse:
    """(fork) 回收站里全部批次的数量与占用, 设置页「清空回收站」用.

    片库目录打不开 (网盘没挂上 / 断线) 时不报错, 返回 ``root_missing``: 设置页对每个库都取这份摘要.
    """
    library = await repo.get_library(library_id)
    if library is None:
        raise HTTPException(status_code=404, detail="Library not found")
    root = Path(library.path)
    if not await path_is_dir(root):
        return ImageTrashSummaryResponse(batches=0, bytes=0, names=[], listed_bytes=0, root_missing=True)
    try:
        usage = await trash_usage(root)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"回收目录读不出: {exc.strerror or type(exc).__name__}") from exc
    return ImageTrashSummaryResponse(
        batches=len(usage.names), bytes=usage.bytes, names=usage.names, listed_bytes=usage.listed_bytes
    )


@router.post("/{library_id}/image-trash/restore")
async def restore_image_trash(
    library_id: int, req: ImageTrashRestoreRequest, repo: RepoDep, runtime: RuntimeDep
) -> ImageTrashRestoreResponse:
    """逐条还原旧图片. 原位置已有文件先挪进新的还原批次, 因此还原可撤销.

    与同库的整理 / 删除任务互斥: 任务持锁时返回 409, 不排队等待.
    """
    root = await _library_root(repo, library_id)
    lock = await runtime.library_locks.get(library_id)
    if lock.locked():
        raise HTTPException(status_code=409, detail="该库有整理或删除任务正在执行, 请稍后重试")
    async with lock:
        results = await restore_from_trash(root, req.items, TrashBatch.start(TrashBatchKind.RESTORE))
    tally = Counter(result.outcome for result in results)
    logger.info("image trash restored", library_id=library_id, **{k.value: v for k, v in tally.items()})
    return ImageTrashRestoreResponse(
        results=results,
        restored=tally[RestoreOutcome.RESTORED],
        missing=tally[RestoreOutcome.MISSING],
        failed=tally[RestoreOutcome.FAILED],
    )


@router.post("/{library_id}/image-trash/purge")
async def purge_image_trash(
    library_id: int, req: TrashPurgeRequest, repo: RepoDep, runtime: RuntimeDep, config: ConfigDep
) -> TrashPurgeResponse:
    """永久清理回收站里的批次 (不可撤销, 写清理记录). 与同库的整理 / 删除任务互斥: 任务持锁时返回 409.

    (fork) 界面入口在设置页的「回收站」块: 只清确认框里列出、随请求传来的批次名, 之后新进回收站的不动, 个数记在 ``kept``.
    回收站面板只做恢复. 只认本人 (``api/human_only.py``).
    """
    if not req.batches and not req.expired:
        raise HTTPException(status_code=422, detail="没有指定要清理的批次")
    root = await _library_root(repo, library_id)
    lock = await runtime.library_locks.get(library_id)
    if lock.locked():
        raise HTTPException(status_code=409, detail="该库有整理或删除任务正在执行, 请稍后重试")
    async with lock:
        kept = 0
        if req.batches:  # (fork) 持锁后数: 没列在请求里的一个不动, 只报个数
            kept = len(set((await trash_usage(root)).names) - set(req.batches))
        summary = await purge_batches(root, req.batches, reason="手动清理") if req.batches else None
        if req.expired:
            settings = config.hot.trash
            expired = await purge_expired(
                root,
                retention_days=settings.retention_days,
                max_bytes=int(settings.max_gb * 1024**3),
            )
            if summary is None:
                summary = expired
            else:
                summary.batches += expired.batches
                summary.bytes += expired.bytes
                summary.failed += expired.failed
    assert summary is not None
    logger.info("trash purged by request", library_id=library_id, batches=summary.batches, bytes=summary.bytes)
    return TrashPurgeResponse(batches=summary.batches, bytes=summary.bytes, failed=summary.failed, kept=kept)
