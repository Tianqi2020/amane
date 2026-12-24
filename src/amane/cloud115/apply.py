"""执行整理清单与按批次撤销: 对 115 做改动的唯一入口.

- 每个目录在本次运行里第一次用到时现列一次, 之后随本次的改动在本地跟着改. 文件与盘点时对不上 (不在了、名字 / 大小 / SHA-1 变了) 就跳过.
- 115 移动文件时目标目录里有同名文件会直接覆盖 (找不回): 改名与移动前都核对目标目录里没有同名项.
- 移进归档文件夹之前先记下文件原来的位置 (``Cloud115Mark.origin``): 来源与卖家只写在原来的文件夹名里.
- 删除只删到 115 回收站. 每一步成功后立即记进 ``cloud115_ops`` (批次 = 任务 id), 撤销按记录倒序做回去.
- 整理腾空的来源文件夹一并删到回收站 (删前现列, 确认是空的).
- 改动没等到 115 应答时先现列目录看做成了没有, 没做成的才重发 (``Applier._sent``).
- 登录失效 / 风控 / 一直连不上就停, 连续 5 项被 115 拒绝也停; 已做的都已记账, 下次接着做.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

import structlog

from .. import task_issues  # (fork)
from ..db.cloud115_models import Cloud115Op, Cloud115OpKind, Cloud115OpReason, Cloud115OpStatus
from ..db.repos.cloud115 import ROOT_ID, child_path
from ..parsing import parse_file_info
from .api import Cloud115Error, Entry, Rejected, StopReason, Unreachable, stop_reason
from .plan import Cloud115PlanKind, DeleteStep
from .scan import list_all, listed_entries

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Generator, Sequence

    from ..db.repos.cloud115 import FileRow
    from ..db.repository import Repository
    from .api import Cloud115Api, RecycledEntry
    from .classify import Classifier
    from .plan import MoveStep
    from .scope import Scope

logger = structlog.get_logger()

MAX_CONSECUTIVE_REJECTED = 5
WRITE_WAITS = (10.0, 60.0, 180.0)
"""改动没等到应答时, 每次去看做成了没有之前等待的秒数; 用完仍没有应答就停."""
_MAX_PROBLEMS = 30
_RECYCLE_PAGE = 100
_RECYCLE_PAGES = 20
"""撤销时最多翻回收站的前这么多页找被删的文件 (最近删的在前)."""


@dataclass
class ApplyReport:
    batch: int
    held: int = 0  # (fork) 暂停处理而没有动的文件数
    undo: bool = False
    total: int = 0
    steps: int = 0
    """对 115 做的改动次数 (删除、移动、改名、新建文件夹、还原各算一次)."""
    deleted: int = 0
    moved: int = 0
    renamed: int = 0
    dirs_created: int = 0
    dirs_removed: int = 0
    restored: int = 0
    skipped: int = 0
    failed: int = 0
    remaining: int = 0
    stopped: StopReason | None = None
    error: str | None = None
    problems: list[str] = field(default_factory=list)
    """跳过与失败的说明 (最多 30 条)."""

    def note(self, text: str) -> None:
        if len(self.problems) < _MAX_PROBLEMS:
            self.problems.append(text)


class StepRefused(Exception):
    """换包时有一步做不了 (现状与记录对不上、会撞名等); 之后的步骤没有做."""


class _Skip(Exception):
    """这一项不做 (现状与记录对不上、会撞名等), 其余照常."""


@contextmanager
def _refusals() -> Generator[None]:
    try:
        yield
    except _Skip as exc:
        raise StepRefused(str(exc)) from None


class _Stop(Exception):
    def __init__(self, reason: StopReason) -> None:
        self.reason = reason
        super().__init__(reason.value)


def _parent_path(path: str) -> str:
    parent = str(PurePosixPath(path).parent)
    return parent if parent != "." else "/"


class _Listing:
    """一个目录的现状 (本次运行里现列一次, 之后本地跟着改)."""

    def __init__(self, entries: list[Entry]) -> None:
        self.by_id = {entry.id: entry for entry in entries}

    def named(self, name: str) -> Entry | None:
        return next((e for e in self.by_id.values() if e.name == name), None)

    def taken(self, name: str, *, by_other_than: str) -> bool:
        """名字是否被别的项占着. 不分大小写: 115 是否把只差大小写的算同名没有文档, 误判的代价只是跳过, 漏判会被覆盖."""
        folded = name.casefold()
        return any(e.name.casefold() == folded and e.id != by_other_than for e in self.by_id.values())

    def add(self, entry: Entry) -> None:
        self.by_id[entry.id] = entry

    def pop(self, entry_id: str) -> Entry | None:
        return self.by_id.pop(entry_id, None)


class Applier:
    def __init__(
        self,
        api: Cloud115Api,
        repo: Repository,
        classifier: Classifier,
        *,
        batch: int,
        scan_id: int,
        scope: Scope,
        step_limit: int | None,
        page_size: int,
        progress: Callable[[int, int, str], Awaitable[None]] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._api = api
        self._sleep = sleep
        self._repo = repo
        self._classifier = classifier
        self._scan_id = scan_id
        self._scope = scope
        self._limit = step_limit
        self._page_size = page_size
        self._progress = progress
        self._listings: dict[str, _Listing] = {}
        self._dir_ids: dict[str, str] = {"/": ROOT_ID}
        """本次用到的目录: 路径 → id."""
        self._emptied: dict[str, str] = {}
        """有文件被移走或删掉的来源目录: id → 路径."""
        self._recycled: list[RecycledEntry] | None = None
        self._consecutive = 0
        self.report = ApplyReport(batch=batch)

    # --- 通用 ---

    async def _listing(self, dir_id: str, *, fresh: bool = False) -> _Listing:
        if fresh or dir_id not in self._listings:
            self._listings[dir_id] = _Listing(await list_all(self._api, dir_id, self._page_size))
        return self._listings[dir_id]

    async def _now(self, dir_id: str) -> _Listing:
        """现列一次, 不换掉 ``_listings`` 里的: 正在做的这一步还拿着那一份."""
        return _Listing(await list_all(self._api, dir_id, self._page_size))

    async def _sent[T](self, write: Callable[[], Awaitable[T]], landed: Callable[[], Awaitable[T | None]]) -> T:
        """发一次改动. 没等到应答时不知道 115 做了没有: 等一会儿, 用 ``landed`` 去看, 做成了返回结果, 没做成 (空) 再发."""
        for wait in WRITE_WAITS:
            try:
                return await write()
            except Unreachable as exc:
                logger.warning("cloud115 change unanswered, checking", error=str(exc), wait_s=wait)
            await self._sleep(wait)
            if (result := await landed()) is not None:
                return result
        return await write()

    async def _send_delete(self, file_id: str, parent_id: str) -> None:
        async def write() -> bool:
            await self._api.delete(file_id)
            return True

        async def landed() -> bool | None:
            return True if file_id not in (await self._now(parent_id)).by_id else None

        await self._sent(write, landed)

    async def _send_mkdir(self, parent_id: str, name: str) -> str:
        async def landed() -> str | None:
            found = (await self._now(parent_id)).named(name)
            return found.id if found is not None and found.is_dir else None

        return await self._sent(lambda: self._api.mkdir(parent_id, name), landed)

    async def _send_rename(self, file_id: str, parent_id: str, name: str) -> None:
        async def write() -> bool:
            await self._api.rename(file_id, name)
            return True

        async def landed() -> bool | None:
            entry = (await self._now(parent_id)).by_id.get(file_id)
            return True if entry is not None and entry.name == name else None

        await self._sent(write, landed)

    async def _send_move(self, file_id: str, target_id: str) -> None:
        async def write() -> bool:
            await self._api.move(file_id, target_id)
            return True

        async def landed() -> bool | None:
            return True if file_id in (await self._now(target_id)).by_id else None

        await self._sent(write, landed)

    async def _record(self, op: Cloud115Op) -> None:
        self.report.steps += 1
        await self._repo.cloud115_add_op(op)

    def _op(
        self,
        kind: Cloud115OpKind,
        reason: Cloud115OpReason,
        file_id: str,
        *,
        name_before: str | None = None,
        name_after: str | None = None,
        parent_before: str | None = None,
        parent_after: str | None = None,
        path_before: str | None = None,
        path_after: str | None = None,
        size: int = 0,
        sha1: str | None = None,
    ) -> Cloud115Op:
        return Cloud115Op(
            batch=self.report.batch,
            kind=kind,
            reason=reason,
            file_id=file_id,
            name_before=name_before,
            name_after=name_after,
            parent_before=parent_before,
            parent_after=parent_after,
            path_before=path_before,
            path_after=path_after,
            size=size,
            sha1=sha1,
        )

    async def _guarded(self, label: str, step: Awaitable[None]) -> bool:
        """跑一项; 单项问题记下后继续, 连续被拒到上限就停. 返回是否做成."""
        try:
            await step
        except _Skip as exc:
            self.report.skipped += 1
            self.report.note(f"{label}: {exc}")
            return False
        except Rejected as exc:
            self.report.failed += 1
            self.report.note(f"{label}: {exc}")
            self._consecutive += 1
            return False
        self._consecutive = 0
        return True

    def _check_streak(self) -> None:
        """连续被拒到上限就停 (在记完这一项之后检查)."""
        if self._consecutive >= MAX_CONSECUTIVE_REJECTED:
            raise _Stop(StopReason.TOO_MANY_REJECTED)

    def _budget_left(self) -> bool:
        return self._limit is None or self.report.steps < self._limit

    async def _tick(self, done: int, message: str) -> None:
        if self._progress is not None:
            await self._progress(done, self.report.total, message)

    def _live(self, listing: _Listing, file_id: str, *, name: str, size: int, sha1: str | None) -> Entry:
        live = listing.by_id.get(file_id)
        if live is None:
            raise _Skip("115 上已经不在原位置 (请重新盘点)")
        if live.name != name or live.size != size or (sha1 and live.sha1 and live.sha1 != sha1):
            raise _Skip("115 上的文件和盘点时不一样了 (请重新盘点)")
        return live

    # --- 执行 ---

    async def run(self, deletes: list[DeleteStep], moves: list[MoveStep], *, paused: int = 0) -> ApplyReport:
        """``paused``: 列清单时已经跳过的暂停处理的文件数."""
        report = self.report
        report.held = paused
        report.total = len(deletes) + len(moves)
        done = 0
        try:
            for step in deletes:
                if not self._budget_left():
                    raise _Stop(StopReason.LIMIT)
                keeper = step.keeper
                if await self._held(  # (fork) 暂停处理: 这一份或要留下的那一份是暂停的片, 都不动
                    step.file.effective_number,
                    keeper.effective_number if keeper else None,
                    paths=(step.file.path, keeper.path if keeper else None),
                ):
                    done += 1
                    continue
                await self._guarded(step.file.path, self._delete(step))
                done += 1
                self._check_streak()
                await self._tick(done, f"已处理 {done} / {report.total}")
            for step in moves:
                if not self._budget_left():
                    raise _Stop(StopReason.LIMIT)
                if await self._held(step.number, step.file.effective_number, paths=(step.file.path,)):  # (fork)
                    done += 1
                    continue
                await self._guarded(step.file.path, self._move(step))
                done += 1
                self._check_streak()
                await self._tick(done, f"已处理 {done} / {report.total}")
            await self._remove_emptied()
        except _Stop as stop:
            report.stopped = stop.reason
        except Cloud115Error as exc:
            report.stopped = stop_reason(exc)
            report.error = str(exc)
        report.remaining = report.total - done
        if report.stopped is not None and report.stopped is not StopReason.LIMIT:
            logger.warning("cloud115 apply stopped", reason=report.stopped.value, error=report.error)
        return report

    async def place(self, new: MoveStep, old: Sequence[FileRow]) -> str:
        """换包的前一半: 确认旧文件都还在、都没变, 再把已经传到 115 的新包移到位, 返回它所在文件夹的 id.

        已经移过去的 (中断后再来一次) 直接返回. 做不了就抛 ``StepRefused``, 旧文件没动.
        """
        with _refusals():
            for row in old:
                self._live(await self._listing(row.parent_id), row.id, name=row.name, size=row.size, sha1=row.sha1)
            folder_id = await self.folder(new.folders)
            if new.file.id not in (await self._listing(folder_id)).by_id:
                await self._move(new)
            return folder_id

    async def folder(self, folders: Sequence[str]) -> str:
        """从根目录逐级找到 (没有就建) 这个文件夹, 返回它的 id."""
        folder_id, path = ROOT_ID, "/"
        for name in folders:
            folder_id = await self._ensure_dir(folder_id, path, name)
            path = child_path(path, name)
        return folder_id

    async def retire(self, old: Sequence[FileRow], reason: Cloud115OpReason) -> None:
        """换包的后一半: 逐个删旧文件, 腾空的文件夹一并删. 已经不在的算删过 (中断后再来一次). 变了的不删, 抛 ``StepRefused``."""
        with _refusals():
            for row in old:
                if row.id in (await self._listing(row.parent_id)).by_id:
                    await self._delete(DeleteStep(reason, row))
        with suppress(_Stop):  # 旧文件夹删不掉不要紧
            await self._remove_emptied()

    async def _held(self, *numbers: str | None, paths: tuple[str | None, ...] = ()) -> bool:
        """(fork) 这一步碰不碰暂停处理的番号; 每步现取快照 (执行途中才加的标记也生效). 清单没就绪时抛异常, 不执行."""
        snapshot = await self._repo.processing_hold_snapshot()
        parsed = (parse_file_info(text=part).number for path in paths if path for part in path.split("/") if part)
        if not any(snapshot.holds(n) for n in (*numbers, *parsed) if n):
            return False
        self.report.held += 1
        return True

    async def _delete(self, step: DeleteStep) -> None:
        row = step.file
        listing = await self._listing(row.parent_id)
        self._live(listing, row.id, name=row.name, size=row.size, sha1=row.sha1)
        if step.keeper is not None:
            keeper = step.keeper
            kept = (await self._listing(keeper.parent_id)).by_id.get(keeper.id)
            if kept is None or not kept.sha1 or (kept.size, kept.sha1) != (keeper.size, keeper.sha1):
                raise _Skip(f"要留下的那一份 ({keeper.path}) 不在了或内容变了, 这份不删")
        await self._send_delete(row.id, row.parent_id)
        listing.pop(row.id)
        self.report.deleted += 1
        await self._record(
            self._op(
                Cloud115OpKind.DELETE,
                Cloud115OpReason(step.kind.value),
                row.id,
                name_before=row.name,
                parent_before=row.parent_id,
                path_before=row.path,
                size=row.size,
                sha1=row.sha1,
            )
        )
        await self._repo.cloud115_index_remove([row.id])
        self._emptied[row.parent_id] = _parent_path(row.path)

    async def _ensure_dir(self, parent_id: str, parent_path: str, name: str) -> str:
        path = child_path(parent_path, name)
        known = self._dir_ids.get(path)
        if known is not None:
            return known
        listing = await self._listing(parent_id)
        found = listing.named(name)
        if found is not None and not found.is_dir:
            raise _Skip(f"{path} 已有同名文件, 建不了文件夹")
        if found is not None:
            dir_id = found.id
        else:
            dir_id = await self._send_mkdir(parent_id, name)
            listing.add(Entry(id=dir_id, parent_id=parent_id, name=name, is_dir=True))
            self._listings[dir_id] = _Listing([])
            self.report.dirs_created += 1
            await self._record(
                self._op(
                    Cloud115OpKind.MKDIR,
                    Cloud115OpReason.ORGANIZE,
                    dir_id,
                    name_after=name,
                    parent_after=parent_id,
                    path_after=path,
                )
            )
            await self._repo.cloud115_index_add_dir(
                dir_id, parent_id=parent_id, name=name, path=path, scan_id=self._scan_id
            )
        self._dir_ids[path] = dir_id
        return dir_id

    async def _move(self, step: MoveStep) -> None:
        row = step.file
        target_id = await self.folder(step.folders)
        source = await self._listing(row.parent_id)
        live = self._live(source, row.id, name=row.name, size=row.size, sha1=row.sha1)
        target = await self._listing(target_id)
        if target.taken(step.name, by_other_than=row.id):
            raise _Skip(f"{step.target_path} 已有同名文件")
        if not self._scope.archived(row.path):
            await self._repo.cloud115_mark_origin(row.id, row.path)
        source_path = _parent_path(row.path)
        current_path = row.path
        if live.name != step.name:
            if source.taken(step.name, by_other_than=row.id):
                raise _Skip(f"原文件夹里已有叫 {step.name} 的文件, 没改名")
            await self._send_rename(row.id, row.parent_id, step.name)
            live = replace(live, name=step.name)
            source.add(live)
            renamed_path = child_path(source_path, step.name)
            self.report.renamed += 1
            await self._record(
                self._op(
                    Cloud115OpKind.RENAME,
                    Cloud115OpReason(step.kind.value),
                    row.id,
                    name_before=row.name,
                    name_after=step.name,
                    parent_before=row.parent_id,
                    path_before=current_path,
                    path_after=renamed_path,
                    size=row.size,
                    sha1=row.sha1,
                )
            )
            await self._repo.cloud115_index_moved(row.id, parent_id=row.parent_id, name=step.name, path=renamed_path)
            current_path = renamed_path
        if row.parent_id != target_id:
            await self._send_move(row.id, target_id)
            source.pop(row.id)
            target.add(replace(live, parent_id=target_id))
            self.report.moved += 1
            await self._record(
                self._op(
                    Cloud115OpKind.MOVE,
                    Cloud115OpReason(step.kind.value),
                    row.id,
                    name_before=step.name,
                    name_after=step.name,
                    parent_before=row.parent_id,
                    parent_after=target_id,
                    path_before=current_path,
                    path_after=step.target_path,
                    size=row.size,
                    sha1=row.sha1,
                )
            )
            await self._repo.cloud115_index_moved(row.id, parent_id=target_id, name=step.name, path=step.target_path)
            if step.kind.value != Cloud115PlanKind.REVIEW.value:  # 还没审核: 原来的文件夹空了也留着
                self._emptied[row.parent_id] = source_path

    async def _remove_emptied(self) -> None:
        """整理腾空的来源文件夹删到回收站, 再往上看它的上级是否也空了. 范围的起点 (归档文件夹、指定的文件夹) 与范围外的不删."""
        roots = self._scope.roots
        pending = dict(self._emptied)
        while pending:
            dir_id, path = max(pending.items(), key=lambda item: item[1].count("/"))
            del pending[dir_id]
            if dir_id == ROOT_ID or path in roots or not self._scope.covers(path) or not self._budget_left():
                continue
            row = await self._repo.cloud115_file(dir_id)
            if row is None or not row.is_dir or row.excluded:
                continue
            removed = [False]
            if not await self._guarded(path, self._remove_if_empty(dir_id, path, row.parent_id, removed)):
                self._check_streak()
                continue
            if removed[0] and row.parent_id != ROOT_ID:
                pending[row.parent_id] = _parent_path(path)

    async def _remove_if_empty(self, dir_id: str, path: str, parent_id: str, removed: list[bool]) -> None:
        """还有东西就留着 (不算跳过); 空的删到回收站, ``removed[0]`` 置真."""
        if (await self._listing(dir_id, fresh=True)).by_id:
            return
        removed[0] = True
        await self._send_delete(dir_id, parent_id)
        self._listings.pop(dir_id, None)
        if parent_id in self._listings:
            self._listings[parent_id].pop(dir_id)
        self.report.dirs_removed += 1
        await self._record(
            self._op(
                Cloud115OpKind.DELETE,
                Cloud115OpReason.EMPTY_DIR,
                dir_id,
                name_before=PurePosixPath(path).name,
                parent_before=parent_id,
                path_before=path,
            )
        )
        await self._repo.cloud115_index_remove([dir_id])

    # --- 撤销 ---

    async def undo(self, batch: int) -> ApplyReport:
        """把批次 ``batch`` 做过的步骤倒序做回去; 已撤销的跳过, 上次撤销失败的再试一次.

        不受每次步数上限约束: 一批本来就是按上限做出来的, 撤到一半停下会留下半批.
        """
        report = self.report
        report.undo = True
        ops = [op for op in await self._repo.cloud115_ops(batch) if op.status != Cloud115OpStatus.UNDONE]
        report.total = len(ops)
        refresh: dict[str, str] = {}
        done = 0
        try:
            for op in reversed(ops):
                label = op.path_before or op.path_after or op.file_id
                if await self._held(paths=(op.path_before, op.path_after, op.name_before, op.name_after)):  # (fork)
                    done += 1
                    continue
                problems_before = len(report.problems)
                ok = await self._guarded(label, self._undo_op(op, refresh))
                assert op.id is not None
                if ok:
                    await self._repo.cloud115_op_status(op.id, Cloud115OpStatus.UNDONE)
                else:
                    message = report.problems[-1] if len(report.problems) > problems_before else "撤销失败"
                    await self._repo.cloud115_op_status(op.id, Cloud115OpStatus.UNDO_FAILED, message)
                done += 1
                self._check_streak()
                await self._tick(done, f"已撤销 {done} / {report.total}")
        except _Stop as stop:
            report.stopped = stop.reason
        except Cloud115Error as exc:
            report.stopped = stop_reason(exc)
            report.error = str(exc)
        report.remaining = report.total - done
        await self._refresh(refresh)
        return report

    async def _undo_op(self, op: Cloud115Op, refresh: dict[str, str]) -> None:
        if op.kind == Cloud115OpKind.DELETE:
            await self._restore(op)
            if op.parent_before is not None and op.path_before is not None:
                refresh[op.parent_before] = _parent_path(op.path_before)
        elif op.kind == Cloud115OpKind.MOVE:
            await self._undo_move(op)
        elif op.kind == Cloud115OpKind.RENAME:
            await self._undo_rename(op)
        elif op.kind == Cloud115OpKind.MKDIR:
            await self._undo_mkdir(op)
        else:
            raise _Skip(f"不认识的操作 {op.kind}")

    async def _find_recycled(self, op: Cloud115Op) -> RecycledEntry | None:
        if self._recycled is None:
            self._recycled = []
            for page in range(_RECYCLE_PAGES):
                items = await self._api.recycled(page * _RECYCLE_PAGE, _RECYCLE_PAGE)
                self._recycled.extend(items)
                if len(items) < _RECYCLE_PAGE:
                    break
        by_id = next((item for item in self._recycled if item.file_id == op.file_id), None)
        if by_id is not None:
            return by_id
        return next(
            (
                item
                for item in self._recycled
                if item.file_id is None and item.name == op.name_before and item.size == op.size
            ),
            None,
        )

    async def _restore(self, op: Cloud115Op) -> None:
        item = await self._find_recycled(op)
        if item is None:
            raise _Skip("回收站里找不到它 (可能已被清空或过期)")
        await self._api.restore(item.recycle_id)
        if self._recycled is not None:
            self._recycled.remove(item)
        if op.parent_before is not None:
            self._listings.pop(op.parent_before, None)
        self.report.restored += 1
        self.report.steps += 1

    async def _undo_move(self, op: Cloud115Op) -> None:
        if op.parent_after is None or op.parent_before is None or op.path_before is None:
            raise _Skip("记录不完整")
        here = await self._listing(op.parent_after)
        live = here.by_id.get(op.file_id)
        if live is None:
            raise _Skip("文件已不在整理后的位置")
        try:
            back = await self._listing(op.parent_before)
        except Rejected as exc:
            raise _Skip("原来的文件夹已不在") from exc
        if back.taken(live.name, by_other_than=op.file_id):
            raise _Skip(f"原来的文件夹里已有叫 {live.name} 的文件")
        await self._send_move(op.file_id, op.parent_before)
        here.pop(op.file_id)
        back.add(replace(live, parent_id=op.parent_before))
        self.report.moved += 1
        self.report.steps += 1
        await self._repo.cloud115_index_moved(
            op.file_id,
            parent_id=op.parent_before,
            name=live.name,
            path=child_path(_parent_path(op.path_before), live.name),
        )

    async def _undo_rename(self, op: Cloud115Op) -> None:
        if op.name_before is None or op.name_after is None:
            raise _Skip("记录不完整")
        row = await self._repo.cloud115_file(op.file_id)
        parent_id = row.parent_id if row is not None else op.parent_before
        if parent_id is None:
            raise _Skip("找不到文件所在的文件夹")
        listing = await self._listing(parent_id)
        live = listing.by_id.get(op.file_id)
        if live is None:
            raise _Skip("文件已不在原位置")
        if live.name != op.name_after:
            raise _Skip("名字之后又被改过, 不动")
        if listing.taken(op.name_before, by_other_than=op.file_id):
            raise _Skip(f"同一文件夹里已有叫 {op.name_before} 的文件")
        await self._send_rename(op.file_id, parent_id, op.name_before)
        listing.add(replace(live, name=op.name_before))
        self.report.renamed += 1
        self.report.steps += 1
        if row is not None:
            await self._repo.cloud115_index_moved(
                op.file_id,
                parent_id=parent_id,
                name=op.name_before,
                path=child_path(_parent_path(row.path), op.name_before),
            )

    async def _undo_mkdir(self, op: Cloud115Op) -> None:
        try:
            listing = await self._listing(op.file_id, fresh=True)
        except Rejected:
            return
        if listing.by_id:
            raise _Skip("文件夹里还有东西, 没删")
        await self._send_delete(op.file_id, op.parent_after or ROOT_ID)
        self._listings.pop(op.file_id, None)
        self.report.dirs_removed += 1
        self.report.steps += 1
        await self._repo.cloud115_index_remove([op.file_id])

    async def _refresh(self, dirs: dict[str, str]) -> None:
        """还原了文件的目录重新列一次写回索引 (出错不影响撤销结果)."""
        for dir_id, path in dirs.items():
            try:
                entries = await list_all(self._api, dir_id, self._page_size)
            except Cloud115Error as exc:
                task_issues.warn("撤销后更新 115 目录索引", path, exc)
                logger.info("cloud115 refresh after undo failed", dir_path=path, error=str(exc))
                continue
            listed = await asyncio.to_thread(listed_entries, entries, path, self._classifier, self._scope)
            await self._repo.cloud115_store_listing(self._scan_id, dir_id, path, listed)
