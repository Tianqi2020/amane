"""TEST_MODE_UNDO: 把测试模式账本里的改动倒序全部撤回.

文件系统条目的撤回规则见 ``library/undo.py``; 这里负责库锁、数据库路径的回退、进度与后继.
数据库只回退被挪动视频的 ``MediaFile.path`` (整理到别的库时含 ``library_id``); 被删掉的索引行不恢复, 涉及的库随后排一次 REFRESH 让文件重新入库.
撤回自己的操作不进账本: 撤回只用不记账的底层操作.
"""

import asyncio
import os
from contextlib import AsyncExitStack, suppress
from functools import partial
from pathlib import Path

import structlog

from .. import failures, task_issues  # (fork)
from ..db.models import Library, TaskType
from ..db.repository import Repository
from ..library.journal import JournalEntry, JournalOp, get_journal
from ..library.undo import UndoOutcome, UndoStatus, plan_undo, sweep_undo_roots, undo_fs_entry
from ..library.watch_suspension import get_watch_suspension
from ..organize.worklog import RestoredMove, record_restored
from ..utils.path import nfc_path, path_key
from ..utils.settle import finish_despite_cancel, settle_before_cancel
from ._common import (
    LibraryTaskLocks,
    stalled_postpone,  # (fork, Q425)
)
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


def pair_media_paths(entries: list[JournalEntry]) -> list[list[JournalEntry]]:
    """撤回顺序与单元: 文件条目倒序; 每条 MEDIA_PATH 和与它配对的 MOVE 是一个单元 (MOVE 在前), 未配对的放最后.

    一个单元要么整个做完要么整个没做 (取消切不开)."""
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
    units = [
        [e, partner[e.seq]] if e.seq in partner else [e] for e in reversed(entries) if e.op is not JournalOp.MEDIA_PATH
    ]
    units += [[e] for e in reversed(unpaired)]
    return units


class _LastUnitFailed(Exception):
    """(fork, Q610) 最后一个单元有没撤成的: 让 ``finish_despite_cancel`` 照记取消, 不按完成记."""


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
        # (fork, Q610) 按载荷对象记做到哪了, 取消或崩溃时 ``failure_result`` 取走
        self._reports: dict[int, TestModeUndoResult] = {}

    def failure_result(self, payload: TestModeUndoPayload) -> TestModeUndoResult | None:
        """取消或崩溃时留下已撤回的部分."""
        return self._reports.pop(id(payload), None)

    async def handle(self, payload: TestModeUndoPayload) -> TaskResult[TestModeUndoResult]:
        await wait_detached_organize()  # 被取消后还在收尾的整理先做完, 撤回按完整的账本进行
        journal = get_journal()
        libraries = await self._repo.list_libraries()
        # 库外条目 (链接树等) 没有所属库可锁, 所以像 commit 一样持全部库锁.
        wanted = sorted(lib.id for lib in libraries if lib.id is not None)
        result = TestModeUndoResult()
        touched: set[int] = set()
        restored: list[JournalEntry] = []
        if waiting := await stalled_postpone(self._repo, wanted):  # (fork, Q425)
            return waiting
        async with AsyncExitStack() as stack:
            # 与 ORGANIZE / DELETE 共用库锁, 按 id 升序依次获取以避免死锁.
            for lib_id in wanted:
                await stack.enter_async_context(await self._locks.get(lib_id))
            locked = set(wanted)
            entries = journal.effective_entries()
            if payload.through_seq is not None and any(e.seq > payload.through_seq for e in entries):  # (fork)
                raise RuntimeError("确认之后账本里又有了新记录, 没有撤回任何东西; 请看过再点撤回")
            # 上次撤回中途中断时已处理完的条目: 不再动手, 只在收尾时从账本里去掉; 但配对判断要看整张账本.
            resolved: set[int] = {e.seq for e in entries if e.undone}
            entries_todo = [e for e in entries if not e.undone]
            processed: list[JournalEntry] = []
            total = 0  # (fork, Q610) 单元分好后按单元算
            max_seq = max((e.seq for e in entries), default=0)
            blocked = await asyncio.to_thread(plan_undo, entries)
            # 数据库路径 (MEDIA_PATH) 与它对应的那一次挪动 (path、dest 相同的 MOVE) 是一个单元: 文件一挪回就改回数据库路径,
            # 不把窗口留到整批结束, 取消也切不开. 一条 MEDIA_PATH 只配一条 MOVE: 取 seq 比它小、离它最近且还没被配走的那条
            # (同一文件 A→B、B→A、A→B 往返时 path/dest 重复, 不能把几条都挂在同一处); 没配上的 MEDIA_PATH 排在最后.
            # 单元里有一条属于拿锁之后才出现的库: 整个单元留在账本里等下一次.
            libs = {e.seq: entry_library(e, libraries) for e in entries_todo}
            units = [
                unit
                for unit in pair_media_paths(entries_todo)
                if all(libs[e.seq] is None or libs[e.seq] in locked for e in unit)
            ]
            self._reports[id(payload)] = result
            total = sum(len(unit) for unit in units)
            await self.report_progress(0, total, "undo")
            # 文件先挪回、数据库路径最后才改回: 这段时间监控会把挪回来的文件当新文件重新登记 / 刮削 / 整理,
            # 原行成幽灵. 还原期间让监控忽略涉及的库; 数据库路径改回后, 涉及的库另排 REFRESH 补上真正的新增.
            # handler 本就持有全部库锁, 暂停也覆盖全部库的根目录: 整理可能把文件挪到别的库再还原回来, 不必猜涉及哪些库.
            suspend_roots = [r for lib in libraries if lib.id in locked for r in lib.roots] if entries_todo else []
            followups: list[FollowupTask] = []
            concluded = False
            done = 0

            async def undo_unit(unit: list[JournalEntry]) -> None:
                for entry in unit:
                    await self._undo_and_record(
                        entry,
                        libs[entry.seq],
                        blocked.get(entry.seq),
                        result,
                        resolved=resolved,
                        processed=processed,
                        restored=restored,
                        touched=touched,
                    )

            async def report(unit: list[JournalEntry]) -> None:
                nonlocal done
                for entry in unit:
                    done += 1
                    await self.report_progress(done, total, entry.path or "")

            async def conclude() -> None:
                """(fork, Q610) 撤过的条目随后就从账本里去掉, 下次撤回不会再处理, 所以去掉它们和收尾一起做完."""
                nonlocal concluded
                concluded = True
                journal.retain(
                    lambda current: [e for e in current if e.seq not in resolved and (e.effective or e.seq > max_seq)]
                )
                await asyncio.to_thread(sweep_undo_roots, processed)  # (fork)
                # (fork) 监控暂停期间做: 先把放回的弃置片登记回去, 免得被当成新文件
                if self._discards is not None:
                    # 上次中断时已撤、收尾没做完的条目一起算上: 放回了原文件的弃置片这次补做收尾
                    undone = [e for e in entries if e.seq in resolved]
                    await self._discards.after_test_undo({path_key(p) for e in undone for p in (e.path, e.dest) if p})
                await self._note_worklogs(restored, libraries)

            # 暂停期间监控丢掉的事件靠 REFRESH 补上: 给所有被暂停的库排一次 (不只撤回过东西的库).
            async def queue_refresh() -> None:
                refresh_libs = sorted(locked) if entries_todo else sorted(touched)
                followups.extend(await self._refresh_followups(refresh_libs, libraries))

            async def last_step(unit: list[JournalEntry]) -> None:
                before = result.skipped + result.failed
                await undo_unit(unit)
                await report(unit)
                await conclude()
                await queue_refresh()
                if result.skipped + result.failed > before:
                    raise _LastUnitFailed

            async with get_watch_suspension().suspend(suspend_roots):
                try:
                    for unit in units[:-1]:
                        # (fork, Q610) 撤回一个单元和记下它撤过了是一个整体: 开始了就做完再抛取消
                        await settle_before_cancel(undo_unit(unit))
                        await report(unit)
                    if units:
                        # (fork, Q610) 最后一个单元连同收尾不可打断: 这期间的取消作罢, 按完成记; 没撤成则照记取消
                        last = units[-1]
                        late = partial(task_issues.warn_late_cancel, Path(last[0].path or last[0].dest or "").name)
                        with suppress(_LastUnitFailed):  # 没有取消: 失败已记在 result 里
                            await finish_despite_cancel(last_step(last), on_dropped=late)
                finally:
                    # 取消 / 异常时也要把已撤回的条目从账本里去掉并做完它们的收尾, 未处理的原样留下.
                    if not concluded:
                        await settle_before_cancel(conclude())
                if not units:
                    await queue_refresh()
        logger.info(
            "test mode undo completed",
            undone=result.undone,
            noop=result.noop,
            skipped=result.skipped,
            failed=result.failed,
        )
        self._reports.pop(id(payload), None)
        return TaskResult(True, result=result, followups=followups)

    async def _refresh_followups(self, lib_ids: list[int], libraries: list[Library]) -> list[FollowupTask]:
        # 撤回期间库可能已被删 (删库接口在撤回排队 / 运行时拒绝, 这里再兜一层): 跳过, 不让一个缺失的库把整个撤回标失败.
        current_ids = {lib.id for lib in await self._repo.list_libraries()}
        followups: list[FollowupTask] = []
        for lib_id in lib_ids:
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
        return followups

    async def _undo_and_record(
        self,
        entry: JournalEntry,
        lib_id: int | None,
        blocked: str | None,
        result: TestModeUndoResult,
        *,
        resolved: set[int],
        processed: list[JournalEntry],
        restored: list[JournalEntry],
        touched: set[int],
    ) -> None:
        """撤回一条并记下结果."""
        outcome = await self._undo_one(entry, blocked)
        processed.append(entry)
        journal = get_journal()
        match outcome.status:
            case UndoStatus.UNDONE:
                result.undone += 1
                resolved.add(entry.seq)
                if entry.op is JournalOp.MEDIA_PATH and entry.path and entry.dest:
                    restored.append(entry)
                await asyncio.to_thread(journal.mark_undone, entry.seq)
                if lib_id is not None:
                    touched.add(lib_id)
            case UndoStatus.NOOP:
                result.noop += 1
                resolved.add(entry.seq)
                await asyncio.to_thread(journal.mark_undone, entry.seq)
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
