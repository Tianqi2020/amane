"""DELETE: 按用户确认过的清单删除文件与目录, 删除对应索引, 按需剪枝."""

from __future__ import annotations

import asyncio
import os
import stat
from bisect import bisect_left
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path, PurePath
from typing import TYPE_CHECKING

import structlog

from .. import task_issues  # (fork)
from ..db.models import TaskErrorKind
from ..db.repo_types import RemovedMediaFiles
from ..library import (
    MEDIA_EXTENSIONS,
    CleanupInventory,
    DeleteOutcome,
    DeleteTally,
    InventoryEntry,
    InventoryReason,
    InventoryStore,
    OrphanScan,
    ancestor_dirs,
    delete_target,
    op_intents,
    prune_empty_dirs,
    same_path,
)
from ..library.cleanup.footprint import LIKELY_VIDEO_EXTENSIONS
from ..library.cleanup.inventory import InventoryEntryKind
from ..library.cleanup.orphan import JunkKind, classify_junk
from ..library.cleanup.tree_check import file_refusal, tree_refusal
from ..library.delete import EMPTY_ROOT_CODE, EMPTY_ROOT_HINT  # (fork)
from ..library.presence import RootState, confirm_missing
from ..library.recycle import RecycleBatch, TrashBatchKind
from ..utils.path import is_name_surrogate, path_key
from ..utils.settle import finish_despite_cancel, settle_before_cancel
from ..utils.threads import in_thread, path_is_dir
from ._common import (
    LibraryTaskLocks,
    stalled_postpone,  # (fork, Q425)
)
from .duration_review import recheck_after_removal
from .models import DeletePayload, DeleteResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..config import HotSettings, VideoInfoConfig
    from ..db.models import Library
    from ..db.repository import Repository

logger = structlog.get_logger()


class DeleteHandler(TaskHandler[DeletePayload, DeleteResult]):
    """执行一份清单; 不重新扫描, 不重新生成清单.

    清单有 24 小时有效期, 预览到确认之间磁盘会变, 因此每个条目执行前都就地复验一次:

    - 文件条目: 大小或修改时间变了就不删;
    - 目录条目 (含手动选中的剧照目录): 出现影片文件、下载进行中的文件、目录链接, 或预览时不在的新内容就不删,
      执行侧挪目录是整体的, 后来落进去的内容会一起走;
    - 残留条目: 「目录里没有正片」随时会变, 扫描之后落进正片的目录会连同索引行一起被删;
    - 空目录条目: 后来落进去的内容同样会一起走.

    删除不是永久的: 条目整个挪进库内回收目录 (类型 ``delete`` 的批次, 一次任务一个批次), 可在回收站还原,
    之后按保留设置自动清理 (``library/trash_janitor.py``). 复验不通过与挪不动的条目记失败, 不删.

    输入是清单标识、排除项与纳入项, 执行集合恒为清单的子集: 清单之外的路径不可能被删除.
    同库执行期与 ORGANIZE 共用一把锁.
    """

    def __init__(
        self,
        repo: Repository,
        inventory_store: InventoryStore,
        config: HotSettings | None = None,
        *,
        library_locks: LibraryTaskLocks | None = None,
    ):
        super().__init__(payload_t=DeletePayload, result_t=DeleteResult)
        self._repo = repo
        self._inventory_store = inventory_store
        self._config = config
        self._library_locks = library_locks if library_locks is not None else LibraryTaskLocks()
        # (fork, Q610) 按清单标识记做到哪了, 取消或崩溃时 ``failure_result`` 取走
        self._reports: dict[int, Callable[[], DeleteResult]] = {}  # (fork) 按载荷对象记: 同一清单可能提交两次

    def failure_result(self, payload: DeletePayload) -> DeleteResult | None:
        """取消或崩溃时留下已删的部分."""
        report = self._reports.pop(id(payload), None)
        return None if report is None else report()

    def _video_info(self) -> VideoInfoConfig | None:
        return self._config.video_info if self._config is not None else None

    async def handle(self, payload: DeletePayload) -> TaskResult[DeleteResult]:
        inventory = self._inventory_store.get(payload.inventory_id)
        if inventory is None:
            return TaskResult(
                success=False, error="清单不存在或已过期, 请重新扫描后再确认", error_kind=TaskErrorKind.PREVIEW_EXPIRED
            )
        if inventory.library_id != payload.library_id:
            return TaskResult(success=False, error="清单与目标库不一致")

        library = await self._repo.get_library(payload.library_id)
        if library is None:
            return TaskResult(
                success=False, error=f"媒体库 {payload.library_id} 不存在", error_kind=TaskErrorKind.TARGET_MISSING
            )
        assert library.id is not None
        library_root = Path(library.path)
        if not same_path(inventory.root, library_root):
            return TaskResult(success=False, error=f"库路径已变更: {inventory.root} → {library_root}")
        if waiting := await stalled_postpone(self._repo, [payload.library_id]):  # (fork, Q425)
            return waiting
        if not await path_is_dir(library_root):
            return TaskResult(success=False, error=f"不是目录: {library.path}")

        lock = await self._library_locks.get(library.id)
        async with lock:
            # 复验在锁内: 同一份清单被两次提交时, 只有先拿到锁的那次能执行.
            if inventory.executed:
                return TaskResult(
                    success=False,
                    error="该清单已经执行过, 请重新扫描后再确认",
                    error_kind=TaskErrorKind.PREVIEW_EXPIRED,
                )
            # 预检已全部通过, 从这里开始动盘: 清单随即作废, 取消 / 崩溃 / 中途失败都算.
            # 半执行的快照留在面板上只会显示一批磁盘上已经没有的条目, 而重跑它没有意义 —
            # 重跑既不会恢复已删的文件, 也不会补上没删的. 预检失败不置位: 一次都没动盘, 重试是合理的.
            inventory.executed = True
            return await self._execute(payload, inventory, library_root, library)

    async def _execute(
        self,
        payload: DeletePayload,
        inventory: CleanupInventory,
        library_root: Path,
        library: Library,
    ) -> TaskResult[DeleteResult]:
        excluded_keys = _path_keys(payload.exclude, root=library_root)
        included_keys = _path_keys(payload.include, root=library_root)
        targets = [
            entry
            for entry in inventory.entries
            if not _is_excluded(entry.path, excluded=excluded_keys, included=included_keys)
        ]
        excluded = len(inventory.entries) - len(targets)
        # 容器条目 (残留目录) 自身不是删除目标, 但它的子树要整体复验一次, 因此先记下路径.
        containers = {path_key(entry.path): entry.path for entry in inventory.entries if entry.expandable}
        targets = [entry for entry in targets if not entry.expandable]
        orphan_scan = self._orphan_scan(
            library,
            protected_dirs=[Path(p) for p in await self._repo.list_discarded_video_dirs()],
            library_root=library_root,
            scope_dir=inventory.scope_path or library_root,
            patterns=inventory.patterns,
        )
        # 复验的探测按目录记忆: 同一目录下的条目走的是同一趟路, 网络盘上这是删除的主要开销.
        probe = _MediaProbe(orphan_scan=orphan_scan) if orphan_scan is not None else None
        tally = DeleteTally()
        removed_paths: list[Path] = []
        moved: list[tuple[Path, Path]] = []  # (fork) 挪进回收目录的 (原路径, 现路径): 记进删文件行的修改记录
        reverify_rejected = 0
        total = len(targets)
        film_extensions = _film_extensions(self._config)
        task_id = structlog.contextvars.get_contextvars().get("task_id")
        batch = RecycleBatch.start(TrashBatchKind.DELETE, task_id=task_id if isinstance(task_id, int) else None)
        await self.report_progress(0, total, "delete")
        # (fork) 动手前记下: 中途被杀时启动后把已挪走的补删索引行
        token = op_intents.begin(
            "delete",
            library_id=inventory.library_id,
            root=str(library_root),
            targets=[str(entry.path) for entry in targets],
        )
        indexed = pruned = 0
        in_flight: list[Path] = []  # (fork) 正在挪的那一个

        def current_result() -> DeleteResult:
            return DeleteResult(
                deleted=tally.deleted,
                changed=tally.changed,
                failed=tally.failed,
                freed_bytes=tally.freed_bytes,
                trashed_bytes=tally.trashed_bytes,
                trash_batches=batch.names,
                hardlink_items=tally.hardlink_items,
                pruned_dirs=pruned,
                excluded=excluded,
                indexed=indexed,
                reverify_rejected=reverify_rejected,
            )

        self._reports[id(payload)] = current_result

        async def remove(entry: InventoryEntry) -> DeleteOutcome:
            in_flight[:] = [entry.path]
            outcome = await _delete_noting(entry.path, library_root, batch, moved)
            tally.record(outcome)
            if outcome.status != "failed":
                removed_paths.append(entry.path)
            elif outcome.error:
                logger.warning("delete item failed", path=str(entry.path), error=outcome.error)
                if outcome.code == EMPTY_ROOT_CODE:  # (fork) 结果里只有失败条数, 原因另给一行
                    task_issues.warn("删除", "", EMPTY_ROOT_HINT, code=EMPTY_ROOT_CODE)
            in_flight.clear()
            return outcome

        async def delete_one(i: int, entry: InventoryEntry) -> DeleteOutcome:
            # (fork, Q610) 挪和记数是一个整体: 取消时挪走的这一项也算进结果
            outcome = await settle_before_cancel(remove(entry))
            await self.report_progress(i, total, entry.path.name)
            return outcome

        async def finish() -> None:
            nonlocal indexed, pruned
            indexed = await delete_index_rows(
                self._repo, self._video_info(), inventory.library_id, removed_paths, moved
            )
            op_intents.done(token)
            if payload.prune_empty_dirs and removed_paths:
                candidates: set[Path] = set()
                for path in removed_paths:
                    candidates.update(ancestor_dirs(path, library_root=library_root))
                if candidates:
                    pruned = (await prune_empty_dirs(candidates, library_root=library_root)).removed
            await self.report_progress(total, total, "done")

        async def delete_last(entry: InventoryEntry) -> None:
            outcome = await delete_one(total, entry)
            await finish()
            if outcome.status == "failed":
                raise _LastItemFailed

        async def drop_moved(paths: Sequence[Path]) -> None:
            nonlocal indexed
            indexed += await self._drop_moved_rows(inventory.library_id, library_root, paths, token, moved)

        finished = False
        try:
            for i, entry in enumerate(targets, start=1):
                refusal = await _reverify(
                    entry,
                    probe=probe,
                    container=_host_container(entry.path, containers),
                    film_extensions=film_extensions,
                )
                if refusal is not None:
                    # 记成 failed 而不是跳过: 用户确认过的条目没有删除, 结果里必须看得见.
                    tally.record(DeleteOutcome(status="failed", error=refusal))
                    reverify_rejected += 1
                    logger.warning("delete reverify rejected", path=str(entry.path), reason=refusal)
                    await self.report_progress(i, total, entry.path.name)
                    if i == total:
                        # (fork, Q610) 最后一个复验没过: 只剩收尾, 这期间的取消同样作罢
                        late = partial(task_issues.warn_late_cancel, entry.path.name)
                        await finish_despite_cancel(finish(), on_dropped=late)
                        finished = True
                elif i < total:
                    await delete_one(i, entry)
                else:
                    # (fork, Q610) 最后一个连同删库记录不可打断: 这期间的取消作罢, 任务按完成记; 没删成则照记取消
                    late = partial(task_issues.warn_late_cancel, entry.path.name)
                    with suppress(_LastItemFailed):  # 没有取消: 失败已记在 tally 里
                        await finish_despite_cancel(delete_last(entry), on_dropped=late)
                    finished = True
            if not finished:
                await finish()
        except asyncio.CancelledError:
            # (fork) 取消时已经挪走的当场补删库记录 (连在挪的这一项), 不用等下次启动
            if touched := [*removed_paths, *in_flight]:
                await settle_before_cancel(drop_moved(touched))
            raise

        logger.info(
            "delete completed",
            inventory_id=inventory.inventory_id,
            library_id=inventory.library_id,
            deleted=tally.deleted,
            changed=tally.changed,
            failed=tally.failed,
            freed_bytes=tally.freed_bytes,
            trashed_bytes=tally.trashed_bytes,
            trash_batches=batch.names,
            hardlink_items=tally.hardlink_items,
            pruned_dirs=pruned,
            excluded=excluded,
            indexed=indexed,
            reverify_rejected=reverify_rejected,
        )
        self._reports.pop(id(payload), None)
        return TaskResult(True, result=current_result())

    def _orphan_scan(
        self,
        library: Library,
        *,
        protected_dirs: Sequence[Path],
        library_root: Path,
        scope_dir: Path,
        patterns: Sequence[str],
    ) -> OrphanScan | None:
        """复验用的判定设置; 未注入 ``config`` 时跳过复验.

        ``scope_dir`` 与 ``patterns`` 取自清单本身而不是库的当前设置: 扫描从范围目录起算, 用的是
        那次任务实际生效的 patterns (``LibraryScanBase._apply_library`` 允许按任务覆盖), 复验
        按同一份设置才谈得上「同一套条件」.
        """
        if self._config is None:
            return None
        media_extensions = frozenset(self._config.watcher.media_extensions) or MEDIA_EXTENSIONS
        return OrphanScan.from_library(
            library_root=library_root,
            scope_dir=scope_dir,
            subtitle_extensions=library.subtitle_extensions,
            trailer_pattern=library.trailer_pattern,
            patterns=patterns,
            media_extensions=media_extensions,
            protected_dirs=protected_dirs,
        )

    async def _drop_moved_rows(
        self,
        library_id: int,
        library_root: Path,
        paths: Sequence[Path],
        token: str | None,
        moved: Sequence[tuple[Path, Path]] = (),
    ) -> int:
        """返回删掉的索引行数."""
        found = await confirm_missing({path: str(path) for path in paths}, str(library_root))
        # (fork) 库文件夹是空的 (盘可能没挂上): 一行不删, 意图留着, 下次启动时核对
        if found.root is RootState.EMPTY and found.absent:
            return 0
        dropped = await delete_index_rows(self._repo, self._video_info(), library_id, found.absent, moved)
        if not found.unknown:
            op_intents.done(token)
        return dropped


class _LastItemFailed(Exception):
    """(fork, Q610) 最后一个没删成: 让 ``finish_despite_cancel`` 照记取消, 不按完成记."""


async def delete_index_rows(
    repo: Repository,
    video_info: VideoInfoConfig | None,
    library_id: int,
    targets: Sequence[Path],
    moved: Sequence[tuple[Path, Path]] = (),
) -> int:
    """按路径删除已删目标的索引行; 目录目标按前缀. 不触碰 Metadata."""
    if not targets:
        return 0
    keys = _path_keys(targets, root=None)
    removed: list[RemovedMediaFiles] = []
    index = _MovedIndex(moved)  # (fork) 一次建好, 不让每个文件都从头扫一遍挪动清单
    for media in await repo.list_media_files(library_id=library_id, limit=None):
        if media.id is None:
            continue
        if _matches(media.path, exact=keys, subtrees=keys):
            removed.append(await repo.delete_media_file(media.id, moved=index.of(media.path)))
    # 删掉的行连带删了挂在上面的片长审核: 同一份副本剩下的分段 (没被删的) 重判, 否则门卡会放行.
    await recheck_after_removal(repo, video_info, removed)
    return sum(gone.count for gone in removed)


async def _delete_noting(
    path: Path, library_root: Path, batch: RecycleBatch, moved: list[tuple[Path, Path]]
) -> DeleteOutcome:
    """(fork) 删一个目标并记下去向; 取消时在挪的这一项也记得到."""
    outcome = await delete_target(path, library_root=library_root, batch=batch)
    if outcome.moved is not None:
        moved.append(outcome.moved)
    return outcome


class _MovedIndex:
    """(fork) 挪动清单按原路径和所在目录建索引."""

    def __init__(self, moved: Sequence[tuple[Path, Path]]) -> None:
        self._moved = moved
        self._by_path: dict[Path, list[int]] = {}
        names: dict[Path, list[tuple[str, int]]] = {}
        for position, (original, _) in enumerate(moved):
            item = Path(os.path.normcase(str(original)))
            self._by_path.setdefault(item, []).append(position)
            names.setdefault(item.parent, []).append((item.name, position))
        self._by_dir = {parent: sorted(listed) for parent, listed in names.items()}

    def of(self, media_path: str) -> list[tuple[Path, Path]]:
        """恢复这个文件行时要一起搬回的: 它自己、装着它的目录、同目录里跟着它起名的字幕图片等. 它自己排最前."""
        video = Path(os.path.normcase(media_path))
        found: set[int] = set()
        for candidate in (video, *video.parents):
            found.update(self._by_path.get(candidate, ()))
        listed = self._by_dir.get(video.parent, [])
        for prefix in (f"{video.stem}.", f"{video.stem}-"):
            at = bisect_left(listed, (prefix,))
            while at < len(listed) and listed[at][0].startswith(prefix):
                found.add(listed[at][1])
                at += 1
        out = [self._moved[position] for position in sorted(found)]
        return sorted(out, key=lambda pair: os.path.normcase(str(pair[0])) != str(video))


def _path_keys(paths: Sequence[str | Path], *, root: Path | None) -> set[str]:
    """把目标或排除项归约成一个集合, 供 ``_matches`` 按分量命中.

    逐条目 × 逐目标的比较在万级规模下是数十分钟量级, 且跑在事件循环上 (DELETE 还持有同库锁).
    相对路径按清单库根解释; 文件路径放进前缀集合也无害 — 文件路径下没有子孙.
    """
    keys: set[str] = set()
    for raw in paths:
        candidate = Path(raw)
        if root is not None and not candidate.is_absolute():
            candidate = root / candidate
        keys.add(path_key(candidate))
    return keys


def _matches(path: str | Path, *, exact: set[str], subtrees: set[str]) -> bool:
    """路径是否命中集合: 与某项相等, 或落在某项之下 (逐级查父目录)."""
    key = PurePath(path_key(path))
    if os.fspath(key) in exact:
        return True
    return any(os.fspath(parent) in subtrees for parent in key.parents)


def _is_excluded(path: str | Path, *, excluded: set[str], included: set[str]) -> bool:
    """路径是否被排除在删除集合之外.

    排除项与纳入项互为祖先时按最深的一条判定: 面板用「排除一个目录 + 纳入其中一项」表达
    「保留这个目录, 但删掉里面的某一项」, 用户刚点的那条一定更深. 同一路径同时出现在两组时
    按纳入处理 — 面板的开关不会同时产出这两条, 这里只固定 API 侧的行为.
    """
    return _deepest_depth(path, excluded) > _deepest_depth(path, included)


def _deepest_depth(path: str | Path, keys: set[str]) -> int:
    """命中路径的最深键的深度; 没命中返回 -1. ``PurePath.parents`` 由深到浅, 首个命中即最深."""
    key = PurePath(path_key(path))
    for candidate in (key, *key.parents):
        if os.fspath(candidate) in keys:
            return len(candidate.parts)
    return -1


@dataclass(frozen=True, slots=True)
class _LevelFacts:
    """某一层的复验事实: 本层有没有媒体, 有没有不可删除的文件子项 (下载进度).

    读不到时只填 ``unreadable``: 调用方按拒绝处理 (保守), 但给出的原因与「有媒体」分开.
    """

    has_media: bool = False
    veto: bool = False
    unreadable: str | None = None


@dataclass
class _MediaProbe:
    """一趟删除里的探测缓存.

    复验要把条目的祖先链逐级列出, 同一目录下的条目经过同一串目录: 云下载库的 4421 个残留
    条目分布在约 1095 个目录里, 按目录记住结果即可省下重复的列目录调用. 容器子树的复验同样
    只做一次 — 一个容器下的条目共用一个结论.
    """

    orphan_scan: OrphanScan
    levels: dict[Path, _LevelFacts] = field(default_factory=dict)
    subtrees: dict[Path, str | None] = field(default_factory=dict)

    def level(self, directory: Path) -> _LevelFacts:
        cached = self.levels.get(directory)
        if cached is None:
            cached = _level_facts(directory, orphan_scan=self.orphan_scan)
            self.levels[directory] = cached
        return cached

    def ancestor_refusal(self, directory: Path) -> str | None:
        """目录自身或其任一祖先的直接子项里出现了媒体即拒绝; 读不到同样拒绝 (保守).

        只遍历到扫描范围那一层: 更上面的层扫描时没有检查过, 据此否决会把清单里本来成立的
        条目全部拒绝.
        """
        scope = self.orphan_scan.scope_dir
        current = directory
        while True:
            facts = self.level(current)
            if facts.unreadable is not None:
                return facts.unreadable
            if facts.has_media:
                return "目录的祖先里出现了媒体"
            if current == scope or current.parent == current:
                return None
            current = current.parent

    def level_refusal(self, directory: Path) -> str | None:
        """本层出现了下载进度: 扫描侧据此不登记这一层的文件, 复验照同一道门."""
        facts = self.level(directory)
        if facts.unreadable is not None:
            return facts.unreadable
        return "本层出现了下载进度" if facts.veto else None

    def subtree_refusal(self, directory: Path) -> str | None:
        """整棵子树的复验结论; 同一个容器的条目共用一次遍历."""
        if directory not in self.subtrees:
            self.subtrees[directory] = _reverify_subtree(directory, orphan_scan=self.orphan_scan)
        return self.subtrees[directory]


def _host_container(path: Path, containers: dict[str, Path]) -> Path | None:
    """条目所属的容器 (残留目录) 路径; 不在任何容器下时返回 None. 由深到浅取首个命中."""
    key = PurePath(path_key(path))
    for candidate in (key, *key.parents):
        container = containers.get(os.fspath(candidate))
        if container is not None:
            return container
    return None


def _film_extensions(config: HotSettings | None) -> frozenset[str]:
    """复核认作影片的扩展名: 与预览时的独占判定同一口径 (设置里的视频扩展名并上常见视频扩展名)."""
    configured = (
        frozenset(ext.lower() for ext in config.watcher.media_extensions) if config is not None else frozenset()
    )
    return configured | MEDIA_EXTENSIONS | LIKELY_VIDEO_EXTENSIONS


@in_thread
def _reverify(
    entry: InventoryEntry,
    *,
    probe: _MediaProbe | None,
    container: Path | None,
    film_extensions: frozenset[str],
) -> str | None:
    """条目是否仍然成立; 不成立时返回原因.

    判定复用扫描侧的谓词 (``orphan.py``), 事实就地读取; 遍历另写一份, 见
    ``_reverify_subtree``, 两处的判定顺序必须一致:

    - 文件条目: 大小或修改时间与预览时不同即拒绝 (``tree_check.file_refusal``);
    - 目录条目 (手动选中的, 含剧照目录): 与预览时的独占判定同口径 (``tree_check.tree_refusal``) — 出现影片文件、
      下载进行中的文件、目录链接, 或预览时不在的新内容即拒绝;
    - 残留条目: 宿主容器的整棵子树复验一次 (子树里出现媒体、不可删除的子项、未识别的文件
      都不再成立), 再加上每一级祖先的直接子项 — 祖先旁边出现媒体同样不再成立;
    - 库根与扫描范围目录的条目没有容器: 扫描时只看本层, 复验同样只看本层 (含下载进度);
    - 空目录条目: 目录不再为空即拒绝, 执行侧删目录是递归的, 后来落进去的内容会一起没;
    - 冷却期不重复施加: 条目已经过用户确认, 再按时间否决只会让条目静默地不被删除;
    - 只复验磁盘事实, 不重算设置: 小于最小视频大小的条目按扫描时的阈值判定, 库设置改了应当重扫, 不在这里兜底.
    """
    if entry.reason is InventoryReason.EMPTY_DIR:
        return _reverify_empty_dir(entry.path)
    if entry.kind is InventoryEntryKind.FILE:
        refusal = file_refusal(entry.path, size=entry.size, mtime_ns=entry.mtime_ns, ino=entry.ino)
        if refusal is not None:
            return refusal
    elif entry.kind is InventoryEntryKind.DIR and entry.reason is not InventoryReason.ORPHAN:
        return tree_refusal(entry.path, snapshot=entry.snapshot, film_extensions=film_extensions)
    if entry.reason is not InventoryReason.ORPHAN or probe is None:
        return None
    if container is not None:
        refusal = probe.subtree_refusal(container)
        if refusal is not None:
            return refusal
        return probe.ancestor_refusal(container)
    judged = entry.path.parent
    return probe.ancestor_refusal(judged) or probe.level_refusal(judged)


def _read_dir(directory: Path) -> tuple[list[os.DirEntry[str]], str | None]:
    """列目录; 返回子项与读不到的原因.

    目录已经不在磁盘上不算失败: 条目与它一起没了, 交给执行侧按「已不存在」记账 (``changed``).
    """
    try:
        with os.scandir(directory) as scanned:
            return list(scanned), None
    except FileNotFoundError:
        return [], None
    except OSError as exc:
        return [], f"目录无法读取: {exc}"


def _reverify_empty_dir(directory: Path) -> str | None:
    children, unreadable = _read_dir(directory)
    if unreadable is not None:
        return unreadable
    return "目录不再是空的" if children else None


def _reverify_subtree(directory: Path, *, orphan_scan: OrphanScan) -> str | None:
    """整棵子树的复验: 与扫描时的条件同口径 (冷却期除外).

    判定顺序与 `inventory.py::_walk` 一致, 两处修改必须同步: 系统产物先于媒体判据 (``._x.mp4``
    是伴生文件, 不是视频); 可随目录删除的系统产物不否决, 不可删除的子项 (回收目录、版本库、
    下载进度) 否决整棵子树.
    """
    children, unreadable = _read_dir(directory)
    if unreadable is not None:
        return unreadable
    trailer = orphan_scan.trailer_matcher()
    for child in children:
        path = Path(child.path)
        try:
            child_stat = path.lstat()
        except FileNotFoundError:
            # 走到一半消失的子项: 它不可能再是媒体, 跳过.
            continue
        except OSError as exc:
            return f"子项无法读取: {exc}"
        is_dir = stat.S_ISDIR(child_stat.st_mode)
        junk = classify_junk(path, is_dir=is_dir)
        if junk is JunkKind.VETO:
            return f"目录里出现了不可删除的子项: {path.name}"
        if is_dir:
            if is_name_surrogate(child_stat):
                # 扫描之后才出现的目录链接 (Windows 的 junction 与挂载点): 它里面有没有媒体
                # 无从判断, 与扫描侧同一口径按拒绝处理.
                return f"目录里出现了目录链接: {path.name}"
            refusal = _reverify_subtree(path, orphan_scan=orphan_scan)
            if refusal is not None:
                return refusal
            continue
        if junk is not None:
            continue
        if orphan_scan.is_media(path, trailer=trailer):
            return f"目录里出现了媒体: {path.name}"
        if not orphan_scan.is_companion(path):
            return f"目录里出现了无法解释的文件: {path.name}"
    return None


def _level_facts(directory: Path, *, orphan_scan: OrphanScan) -> _LevelFacts:
    """该目录的直接子项里的媒体与不可删除的文件子项; 读不到时交给调用方按拒绝处理."""
    children, unreadable = _read_dir(directory)
    if unreadable is not None:
        return _LevelFacts(unreadable=unreadable)
    trailer = orphan_scan.trailer_matcher()
    has_media = False
    veto = False
    for child in children:
        path = Path(child.path)
        try:
            is_dir = stat.S_ISDIR(path.lstat().st_mode)
        except FileNotFoundError:
            continue
        except OSError as exc:
            return _LevelFacts(unreadable=f"子项无法读取: {exc}")
        junk = classify_junk(path, is_dir=is_dir)
        if junk is JunkKind.VETO and not is_dir:
            veto = True
            continue
        if junk is not None or is_dir:
            continue
        if orphan_scan.is_media(path, trailer=trailer):
            has_media = True
    return _LevelFacts(has_media=has_media, veto=veto)
