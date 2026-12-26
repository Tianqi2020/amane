"""TEST_MODE_UNDO: 把测试模式账本里的改动倒序全部撤回.

文件系统条目的撤回规则见 ``library/undo.py``; 这里负责库锁、数据库路径的回退、进度与后继.
数据库只回退被挪动视频的 ``MediaFile.path`` (整理到别的库时含 ``library_id``); 被删掉的索引行不恢复, 涉及的库随后排一次 REFRESH 让文件重新入库.
撤回自己的操作不进账本: 撤回只用不记账的底层操作.
"""

import asyncio
import os
from contextlib import AsyncExitStack
from pathlib import Path

import structlog

from .. import failures  # (fork)
from ..db.models import Library, TaskType
from ..db.repository import Repository
from ..library.journal import JournalEntry, JournalOp, get_journal
from ..library.undo import UndoOutcome, UndoStatus, plan_undo, sweep_undo_roots, undo_fs_entry
from ..library.watch_suspension import get_watch_suspension
from ..organize.worklog import RestoredMove, record_restored
from ..utils.path import nfc_path, path_key
from ..utils.settle import settle_before_cancel
from ._common import LibraryTaskLocks
from .discard import DiscardRestoreHandler
from .file import wait_detached_organize
from .models import (
    TEST_MODE_UNDO_REPORT_LIMIT,
    RefreshPayload,
    ScanMode,
    TestModeUndoPayload,
    TestModeUndoResult,
    UndoReportItem,
)
from .protocol import FollowupTask, TaskHandler, TaskResult

logger = structlog.get_logger()


def entry_library(entry: JournalEntry, libraries: list[Library]) -> int | None:
    """条目所属库的 id; 库外 (链接树等) 的条目为 None."""
    if entry.library_root:
        key = path_key(entry.library_root)
        for lib in libraries:
            if any(path_key(root) == key for root in lib.roots):
                return lib.id
    for candidate in (entry.path, entry.dest):
        if not candidate:
            continue
        for lib in libraries:
            if lib.contains(candidate):
                return lib.id
    return None


def pair_media_paths(entries: list[JournalEntry]) -> list[JournalEntry]:
    """撤回顺序: 文件条目倒序; 每条 MEDIA_PATH 紧跟在与它配对的 MOVE 之后, 未配对的放最后."""
    moves_by_key: dict[tuple[str, str], list[JournalEntry]] = {}
    for e in entries:
        if e.op is JournalOp.MOVE and e.path and e.dest:
            moves_by_key.setdefault((nfc_path(e.path), nfc_path(e.dest)), []).append(e)  # 升序
    partner: dict[int, JournalEntry] = {}  # MOVE.seq -> MEDIA_PATH
    unpaired: list[JournalEntry] = []
    for e in sorted((e for e in entries if e.op is JournalOp.MEDIA_PATH), key=lambda x: x.seq):
        key = (nfc_path(e.path), nfc_path(e.dest)) if e.path and e.dest else None
        candidates = [m for m in moves_by_key.get(key, []) if m.seq < e.seq and m.seq not in partner] if key else []
        if candidates:
            partner[candidates[-1].seq] = e
        else:
            unpaired.append(e)
    ordered: list[JournalEntry] = []
    for e in reversed(entries):
        if e.op is JournalOp.MEDIA_PATH:
            continue
        ordered.append(e)
        if e.seq in partner:
            ordered.append(partner[e.seq])
    ordered += reversed(unpaired)
    return ordered


class TestModeUndoHandler(TaskHandler[TestModeUndoPayload, TestModeUndoResult]):
    __test__ = False

    def __init__(
        self,
        repo: Repository,
        *,
        library_locks: LibraryTaskLocks | None = None,
        discard_restore: DiscardRestoreHandler | None = None,  # (fork)
        data_dir: Path | None = None,  # (fork) 整理记录写不进时的排队文件在这里
    ) -> None:
        super().__init__(payload_t=TestModeUndoPayload, result_t=TestModeUndoResult)
        self._repo = repo
        self._discards = discard_restore  # (fork)
        self._data_dir = data_dir  # (fork)
        self._locks = library_locks if library_locks is not None else LibraryTaskLocks()

    async def handle(self, payload: TestModeUndoPayload) -> TaskResult[TestModeUndoResult]:
        await wait_detached_organize()  # 被取消后还在收尾的整理先做完, 撤回按完整的账本进行
        journal = get_journal()
        libraries = await self._repo.list_libraries()
        # 库外条目 (链接树等) 没有所属库可锁, 所以像 commit 一样持全部库锁.
        wanted = sorted(lib.id for lib in libraries if lib.id is not None)
        result = TestModeUndoResult()
        touched: set[int] = set()
        restored: list[JournalEntry] = []
        async with AsyncExitStack() as stack:
            # 与 ORGANIZE / DELETE 共用库锁, 按 id 升序依次获取以避免死锁.
            for lib_id in wanted:
                await stack.enter_async_context(await self._locks.get(lib_id))
            locked = set(wanted)
            entries = journal.effective_entries()
            # 上次撤回中途中断时已处理完的条目: 不再动手, 只在收尾时从账本里去掉; 但配对判断要看整张账本.
            resolved: set[int] = {e.seq for e in entries if e.undone}
            entries_todo = [e for e in entries if not e.undone]
            processed: list[JournalEntry] = []
            total = len(entries_todo)
            max_seq = max((e.seq for e in entries), default=0)
            blocked = await asyncio.to_thread(plan_undo, entries)
            # 数据库路径 (MEDIA_PATH) 与它对应的那一次挪动 (path、dest 相同的 MOVE) 紧挨着处理: 文件一挪回就改回数据库路径,
            # 不把窗口留到整批结束. 一条 MEDIA_PATH 只配一条 MOVE: 取 seq 比它小、离它最近且还没被配走的那条
            # (同一文件 A→B、B→A、A→B 往返时 path/dest 重复, 不能把几条都挂在同一处); 没配上的 MEDIA_PATH 排在最后.
            ordered = pair_media_paths(entries_todo)
            await self.report_progress(0, total, "undo")
            # 文件先挪回、数据库路径最后才改回: 这段时间监控会把挪回来的文件当新文件重新登记 / 刮削 / 整理,
            # 原行成幽灵. 还原期间让监控忽略涉及的库; 数据库路径改回后, 涉及的库另排 REFRESH 补上真正的新增.
            # handler 本就持有全部库锁, 暂停也覆盖全部库的根目录: 整理可能把文件挪到别的库再还原回来, 不必猜涉及哪些库.
            suspend_roots = [r for lib in libraries if lib.id in locked for r in lib.roots] if entries_todo else []
            async with get_watch_suspension().suspend(suspend_roots):
                try:
                    # (fork) 暂停处理影片的条目不撤回, 原样留在账本里
                    # 每条动手前查标记 (撤回很长, 途中加的标记也要认); 标记没变时沿用上次算出的集合.
                    keys: frozenset[str] | None = None
                    held_paths: set[str] = set()
                    held_media: set[int] = set()
                    for index, entry in enumerate(ordered, start=1):
                        if (current := await self._repo.processing_hold_keys()) != keys:
                            keys = current
                            held_paths = await self._repo.held_paths(
                                [p for e in ordered for p in (e.path, e.dest) if p]
                            )
                            held_media = await self._repo.held_media_ids([e.media_file_id for e in ordered])
                        if entry.media_file_id in held_media or {entry.path, entry.dest} & held_paths:
                            result.held += 1
                            continue
                        lib_id = entry_library(entry, libraries)
                        if lib_id is not None and lib_id not in locked:
                            # 拿锁之后才出现的库: 留在账本里等下一次.
                            continue
                        outcome = await self._undo_one(entry, blocked.get(entry.seq))
                        processed.append(entry)
                        match outcome.status:
                            case UndoStatus.UNDONE:
                                result.undone += 1
                                resolved.add(entry.seq)
                                if entry.op is JournalOp.MEDIA_PATH and entry.path and entry.dest:
                                    restored.append(entry)
                                await settle_before_cancel(asyncio.to_thread(journal.mark_undone, entry.seq))
                                if lib_id is not None:
                                    touched.add(lib_id)
                            case UndoStatus.NOOP:
                                result.noop += 1
                                resolved.add(entry.seq)
                                await settle_before_cancel(asyncio.to_thread(journal.mark_undone, entry.seq))
                            case UndoStatus.SKIPPED | UndoStatus.FAILED:
                                if outcome.status is UndoStatus.SKIPPED:
                                    result.skipped += 1
                                else:
                                    result.failed += 1
                                reason = outcome.reason or ""
                                logger.warning(
                                    "test mode undo not applied",
                                    seq=entry.seq,
                                    op=str(entry.op),
                                    path=entry.path,
                                    status=str(outcome.status),
                                    reason=reason,
                                )
                                if len(result.items) < TEST_MODE_UNDO_REPORT_LIMIT:
                                    result.items.append(
                                        UndoReportItem(
                                            path=entry.path or entry.dest or "",
                                            status="skipped" if outcome.status is UndoStatus.SKIPPED else "failed",
                                            reason=reason,
                                        )
                                    )
                                else:
                                    result.truncated = True
                        await self.report_progress(index, total, entry.path or "")
                finally:
                    # 取消 / 异常时也要把已撤回的条目从账本里去掉, 未处理的原样留下.
                    journal.retain(
                        lambda current: [
                            e for e in current if e.seq not in resolved and (e.effective or e.seq > max_seq)
                        ]
                    )
                    sweep_undo_roots(processed)
                # (fork) 监控暂停期间做: 先把放回的弃置片登记回去, 免得被当成新文件
                if self._discards is not None:
                    undone = [e for e in processed if e.seq in resolved]
                    await self._discards.after_test_undo({path_key(p) for e in undone for p in (e.path, e.dest) if p})
        await self._note_worklogs(restored, libraries)
        followups = []
        # 暂停期间监控丢掉的事件靠 REFRESH 补上: 给所有被暂停的库排一次 (不只撤回过东西的库).
        refresh_libs = sorted(locked) if entries_todo else sorted(touched)
        # 撤回期间库可能已被删 (删库接口在撤回排队 / 运行时拒绝, 这里再兜一层): 跳过, 不让一个缺失的库把整个撤回标失败.
        current_ids = {lib.id for lib in await self._repo.list_libraries()}
        for lib_id in refresh_libs:
            if lib_id not in current_ids:
                continue
            library = next(lib for lib in libraries if lib.id == lib_id)
            refresh = RefreshPayload(library_id=lib_id, scan={ScanMode.add}, scrape=set())
            await refresh.resolve(self._repo)
            followups.append(
                FollowupTask(
                    key=f"refresh:{library.id}", task_type=TaskType.REFRESH, payload=refresh.model_dump(mode="json")
                )
            )
        logger.info(
            "test mode undo completed",
            undone=result.undone,
            noop=result.noop,
            skipped=result.skipped,
            failed=result.failed,
        )
        return TaskResult(True, result=result, followups=followups)

    async def _note_worklogs(self, restored: list[JournalEntry], libraries: list[Library]) -> None:
        """撤回了视频挪动后同步整理工作文件 (Q95): 写在整理时写记录的地方 (来源库的「整理到」库根, 未设则来源库根),
        那里已有工作文件才追加「已还原」行, 不新建."""
        by_id = {lib.id: lib for lib in libraries}
        by_root: dict[str, list[RestoredMove]] = {}
        for entry in restored:
            assert entry.path is not None and entry.dest is not None
            source = next((lib for lib in libraries if lib.contains(entry.path)), None)
            if source is None:
                continue
            target = by_id.get(source.organize_target_id) if source.organize_target_id is not None else None
            root = (target or source).path
            by_root.setdefault(root, []).append(RestoredMove(moved_to=entry.dest, restored_to=entry.path))
        for root, moves in by_root.items():
            await record_restored(Path(root), moves, self._data_dir)

    async def _undo_one(self, entry: JournalEntry, blocked: str | None) -> UndoOutcome:
        try:
            if entry.op is JournalOp.MEDIA_PATH:
                return await self._undo_media_path(entry)
            return await settle_before_cancel(asyncio.to_thread(undo_fs_entry, entry, blocked))
        except Exception as exc:
            logger.warning("test mode undo entry crashed", seq=entry.seq, error=str(exc), exc_info=True)
            return UndoOutcome(UndoStatus.FAILED, str(exc))

    async def _undo_media_path(self, entry: JournalEntry) -> UndoOutcome:
        assert entry.media_file_id is not None and entry.path is not None and entry.dest is not None
        row = await self._repo.get_media_file(entry.media_file_id)
        if row is None:
            return UndoOutcome(UndoStatus.NOOP)
        current = nfc_path(row.path)
        if current == nfc_path(entry.path):
            return UndoOutcome(UndoStatus.NOOP)
        if current != nfc_path(entry.dest):
            return UndoOutcome(UndoStatus.SKIPPED, f"数据库里的路径已不是整理后的路径, 未改回: {row.path}")
        # 只在文件确实回到了旧位置时才改回; 挪动被跳过 (文件还在新位置) 时数据库不动.
        old_there, new_there = await asyncio.to_thread(
            lambda: (os.path.lexists(entry.path or ""), os.path.lexists(entry.dest or ""))
        )
        if not old_there or new_there:
            return UndoOutcome(UndoStatus.SKIPPED, f"文件没有回到原位置, 数据库路径未改回: {entry.path}")
        # 整理到别的库时所属库一并改回.
        write = await self._repo.update_media_file_path(entry.media_file_id, entry.path, entry.library_id)
        if write.updated is not None:
            # 整理已撤回: 这部片的整理意图 (含「附属文件待补」) 作废, 否则启动对账会为它再排一个整理, 把撤回又做回去.
            try:
                await self._repo.clear_organize_intent(entry.media_file_id)
            except Exception as exc:
                logger.warning(
                    "test mode undo: clearing organize intent failed", media_file_id=entry.media_file_id, error=str(exc)
                )
                failures.item(  # (fork)
                    "undo_intent",
                    entry.media_file_id,
                    "有 {n} 个文件撤回后整理记录没清掉, 下次启动可能又被整理回去",
                    f"文件 {entry.media_file_id}: {exc}",
                    hint="重启前请确认这些文件所在库的自动整理是关的",
                )
            return UndoOutcome(UndoStatus.UNDONE)
        return UndoOutcome(UndoStatus.SKIPPED, f"原路径已被另一条记录占用, 未改回: {entry.path}")
