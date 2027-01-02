"""执行整理清单与按批次撤销: 对 115 做改动的唯一入口.

- 每个目录在本次运行里第一次用到时现列一次, 之后随本次的改动在本地跟着改. 文件与盘点时对不上 (不在了、名字 / 大小 / SHA-1 变了) 就跳过.
- 115 移动文件时目标目录里有同名文件会直接覆盖 (找不回): 改名与移动前都核对目标目录里没有同名项.
- 移进归档文件夹之前先记下文件原来的位置 (``Cloud115Mark.origin``): 来源与卖家只写在原来的文件夹名里.
- 删除只删到 115 回收站. 每一步先以「将做」记进 ``cloud115_ops`` (批次 = 任务 id) 再调接口, 成功后改「已做」
  (``Applier.journaled``); 撤销按记录倒序做回去. 停在中间的「将做」在续跑和撤销时按网盘现状核实 (``settle``).
- 整理腾空的来源文件夹一并删到回收站 (删前现列, 确认是空的).
- 改动没等到 115 应答时先现列目录看做成了没有, 没做成的才重发 (``Applier._sent``).
- 登录失效 / 风控 / 一直连不上就停, 连续 5 项被 115 拒绝也停; 已做的都已记账, 下次接着做.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

import structlog

from .. import task_issues  # (fork)
from ..db.cloud115_models import (
    Cloud115File,
    Cloud115Op,
    Cloud115OpKind,
    Cloud115OpReason,
    Cloud115OpStatus,
)
from ..db.repos.cloud115 import ROOT_ID, child_path
from .api import (
    Cloud115Error,
    Entry,
    LoginLost,
    OutsideArchive,
    Rejected,
    StopReason,
    Throttled,
    Unreachable,
    stop_reason,
)
from .classify import derive, match_key
from .guard import Allowance, allow
from .plan import FILM_CATEGORIES, Cloud115PlanKind, DeleteStep
from .scan import list_all, listed_entries
from .settle import COPY_SHOWS_WITHIN, Drive, as_utc, settle

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Generator, Sequence

    from ..db.repos.cloud115 import FileRow
    from ..db.repository import Repository
    from .api import Cloud115Api
    from .classify import Classifier
    from .plan import MoveStep
    from .scope import Scope

logger = structlog.get_logger()

MAX_CONSECUTIVE_REJECTED = 5
WRITE_WAITS = (10.0, 60.0, 180.0)
"""改动没等到应答时, 每次去看做成了没有之前等待的秒数; 用完仍没有应答就停."""
_MAX_PROBLEMS = 30
_FILE_OPS = (Cloud115OpKind.DELETE, Cloud115OpKind.MOVE, Cloud115OpKind.RENAME, Cloud115OpKind.COPY)
_COPY_SHOWS_WAITS = (0.0, 2.0, 5.0, 15.0)
"""复制应答以后, 每次去目标文件夹里找新文件之前等的秒数."""


@dataclass
class ApplyReport:
    batch: int
    undo: bool = False
    total: int = 0
    steps: int = 0
    """对 115 做的改动次数 (删除、移动、改名、新建文件夹、还原各算一次)."""
    deleted: int = 0
    moved: int = 0
    copied: int = 0
    renamed: int = 0
    dirs_created: int = 0
    dirs_removed: int = 0
    restored: int = 0
    skipped: int = 0
    failed: int = 0
    remaining: int = 0
    unreturned: int = 0
    """撤销时没搬回 (或说不准搬没搬) 的文件步数; 不为零就不算撤销完成."""
    stopped: StopReason | None = None
    error: str | None = None
    refused: str | None = None
    """整批撤销没做的原因."""
    problems: list[str] = field(default_factory=list)
    """跳过与失败的说明 (最多 30 条)."""
    unseen: int = 0
    """提交时的清单里没有、现在多出来的项数: 一项也没做."""
    unseen_paths: list[str] = field(default_factory=list)
    """这些项的文件路径 (最多 30 条)."""

    def note(self, text: str) -> None:
        if len(self.problems) < _MAX_PROBLEMS:
            self.problems.append(text)

    def left_unseen(self, paths: Sequence[str]) -> None:
        """记下看过预览以后才多出来、所以没做的项."""
        if not paths:
            return
        self.unseen = len(paths)
        self.unseen_paths = list(paths[:_MAX_PROBLEMS])
        self.note(f"看过清单以后又多出 {len(paths)} 项, 没有执行: 请重新看过清单再执行")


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


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _same_content(entry: Entry, size: int, sha1: str | None) -> bool:
    return not entry.is_dir and entry.size == size and (not sha1 or entry.sha1 == sha1)


def _adopted(listing: _Listing, row: FileRow, name: str) -> Entry | None:
    """目标里已经有的、就是这一份的复制品的那个文件 (内容相同, 叫原名或该叫的名字)."""
    names = {row.name.casefold(), name.casefold()}
    return next(
        (e for e in listing.by_id.values() if _same_content(e, row.size, row.sha1) and e.name.casefold() in names), None
    )


def _undone_since(op: Cloud115Op, since: datetime | None) -> bool:
    """这一步是不是 ``since`` 之后撤销 (或试过没成) 的."""
    return since is not None and op.undone_at is not None and as_utc(op.undone_at) >= as_utc(since)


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
        now: Callable[[], datetime] = _utc_now,
        read_only: Callable[[str], bool],
    ) -> None:
        self._api = api
        self._read_only = read_only
        """复制归档方式下不能动的位置."""
        self._sleep = sleep
        self._now_utc = now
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
        self._drive = Drive(api, page_size)
        self._recovered = False
        self._moving = False
        """同一批打断之前已经做到移动阶段: 清单里的删除都排在它前面, 不再执行."""
        self._deduped = False
        """同一批打断之前删过相同副本: 清单里的垃圾都排在它们前面, 不再删."""
        self._reviewed_ids: set[str] = set()
        self._reviewed_paths: set[str] = set()
        """同一批打断之前放进「待审核」的文件: 这一批不能接着就「审核通过」."""
        self._reviewed_numbers: set[str] = set()
        """这些文件的番号比对键: 它们的附属文件这一批只能跟进「待审核」."""
        self._unanswered = False
        """正在做的这一步有没有发出去却没等到应答过: 有的话之后的拒绝说明不了它没做成."""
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
                self._unanswered = True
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

    async def journaled[T](
        self,
        op: Cloud115Op,
        send: Callable[[], Awaitable[T]],
        apply: Callable[[T], Awaitable[str | None]],
    ) -> T:
        """先记「将做」, 再 ``send`` 调接口; 成功后 ``apply`` 改索引 (返回新的文件 id 或空), 最后改「已做」.

        中间任何一处断掉都留着「将做」, 之后核实. 只有 115 明确拒绝、且之前没有发出去没应答的, 才直接去掉.
        """
        op.status = Cloud115OpStatus.PENDING
        op = await self._repo.cloud115_add_op(op)
        assert op.id is not None
        self._unanswered = False
        try:
            result = await send()
        except Rejected, LoginLost, Throttled:
            if not self._unanswered:
                await self._repo.cloud115_drop_op(op.id)
            raise
        file_id = await apply(result) or op.file_id
        await self._repo.cloud115_confirm_op(op.id, file_id=file_id)
        self.report.steps += 1
        return result

    async def _index_done(self, op: Cloud115Op, file_id: str) -> None:
        """一步做成后索引跟着改."""
        match op.kind:
            case Cloud115OpKind.DELETE:
                await self._repo.cloud115_index_remove([file_id])
            case Cloud115OpKind.MOVE | Cloud115OpKind.RENAME:
                parent_id = op.parent_after or op.parent_before
                if parent_id is not None and op.name_after is not None and op.path_after is not None:
                    await self._repo.cloud115_index_moved(
                        file_id, parent_id=parent_id, name=op.name_after, path=op.path_after
                    )
            case Cloud115OpKind.COPY:
                entries = await self._drive.entries(op.parent_after)
                if entries is not None and (entry := entries.get(file_id)) is not None:
                    await self._index_copy(op, entry)
            case Cloud115OpKind.MKDIR:
                if op.parent_after is not None and op.name_after is not None and op.path_after is not None:
                    await self._repo.cloud115_index_add_dir(
                        file_id,
                        parent_id=op.parent_after,
                        name=op.name_after,
                        path=op.path_after,
                        scan_id=self._scan_id,
                    )

    async def _index_copy(self, op: Cloud115Op, entry: Entry) -> None:
        """复制出来的那一份写进索引."""
        assert op.parent_after is not None and op.path_after is not None and op.path_before is not None
        if op.reason == Cloud115OpReason.RESTORE_ORIGINALS and op.id is not None:
            await self._repo.cloud115_copied_as(op.id, entry.name)
        source_id = op.file_id if op.file_id != entry.id else None
        source = await self._repo.cloud115_file(source_id) if source_id is not None else None
        marks = await self._repo.cloud115_marks([source.id]) if source is not None else {}
        mark = marks.get(source.id) if source is not None else None
        path = child_path(_parent_path(op.path_after), entry.name)
        folders = [part for part in path.split("/")[1:-1] if part]
        found = derive(self._classifier, entry.name, entry.size, is_dir=False, folders=folders)
        manual = source.manual_number if source is not None else None
        number = found.number if manual is None else manual
        # 复制回原文件夹的那一份就在原位置, 不记「归档前在哪」.
        origin = None
        if op.reason != Cloud115OpReason.RESTORE_ORIGINALS:
            archived = self._scope.archived(op.path_before)
            origin = (mark.origin if mark is not None else None) if archived else op.path_before
        row = Cloud115File(
            id=entry.id,
            parent_id=op.parent_after,
            is_dir=False,
            name=entry.name,
            path=path,
            size=entry.size,
            sha1=entry.sha1,
            pick_code=entry.pick_code,
            duration_s=entry.duration_s or (source.duration_s if source is not None else None),
            definition=entry.definition or (source.definition if source is not None else None),
            uploaded_at=entry.created_at,
            category=found.category,
            number=found.number,
            number_from=found.number_from,
            cd=found.cd,
            manual_number=manual,
            match_key=match_key(number) if number else None,
            hold=source.hold if source is not None else False,
            seen_scan=self._scan_id,
        )
        await self._repo.cloud115_index_copied(row, origin=origin, version=mark.version if mark is not None else None)

    async def reconcile(self, batch: int | None = None, *, noted: bool = True) -> None:
        """核实停在「将做」的步骤: 做成了的补成「已做」, 没做成的去掉记录, 说不准的原样留着并记下原因.

        ``batch`` 为空时核实全部批次, 只用于停下了各传输服务的整理与撤销: 别的批次可能正在做.
        """
        for op in await self._repo.cloud115_pending_ops(batch):
            assert op.id is not None
            verdict = await settle(self._drive, op, self._indexed, sleep=self._sleep, now=self._now_utc)
            if verdict.done:
                file_id = verdict.new_id or op.file_id
                await self._index_done(op, file_id)
                await self._repo.cloud115_confirm_op(op.id, file_id=file_id)
            elif verdict.done is False:
                await self._repo.cloud115_drop_op(op.id)
            else:
                label = op.path_before or op.path_after or op.file_id
                why = f"上次停在这一步, 核实不了做没做成: {verdict.note}"
                await self._repo.cloud115_op_status(op.id, Cloud115OpStatus.PENDING, why)
                if noted:
                    self.report.note(f"{label}: {why}")

    async def _indexed(self, file_id: str) -> bool:
        return await self._repo.cloud115_file(file_id) is not None

    async def recover(self) -> bool:
        """整理前核实上次停在半路的步骤 (整理清单要按核实后的索引算), 并接上同一批打断之前做过的 (``_resume``).

        接口不通时记下停止原因并返回假.
        """
        if not self._recovered:
            # 核实之前看: 停在半路、核实下来没做成的记录会被删掉, 但它说明当时已经做到那一步了.
            earlier = await self._repo.cloud115_ops(self.report.batch)
            self._moving = any(op.kind != Cloud115OpKind.DELETE for op in earlier)
            self._deduped = any(op.reason == Cloud115OpReason.IDENTICAL for op in earlier)
            try:
                await self.reconcile()
            except Cloud115Error as exc:
                self.report.stopped = stop_reason(exc)
                self.report.error = str(exc)
                await self._resume()
                return False
            await self._resume()
            self._recovered = True
        return True

    async def _resume(self) -> None:
        """重跑时用同一批的记录: 报告数字与步数接着算, 记下腾空过的来源文件夹与放进「待审核」的文件."""
        report = self.report
        report.steps = report.deleted = report.moved = report.copied = 0
        report.renamed = report.dirs_created = report.dirs_removed = 0
        for op in await self._repo.cloud115_ops(report.batch):
            if op.status == Cloud115OpStatus.UNDONE:
                continue
            if op.reason == Cloud115OpReason.REVIEW:  # 核实不了的也算: 宁可不动
                self._reviewed_ids.add(op.file_id)
                if op.path_after is not None:
                    self._reviewed_paths.add(op.path_after)
            if op.status != Cloud115OpStatus.DONE:
                continue
            report.steps += 1
            match op.kind:
                case Cloud115OpKind.DELETE if op.reason == Cloud115OpReason.EMPTY_DIR:
                    report.dirs_removed += 1
                case Cloud115OpKind.DELETE:
                    report.deleted += 1
                case Cloud115OpKind.MOVE:
                    report.moved += 1
                case Cloud115OpKind.COPY:
                    report.copied += 1
                case Cloud115OpKind.RENAME:
                    report.renamed += 1
                case Cloud115OpKind.MKDIR:
                    report.dirs_created += 1
            left = op.kind == Cloud115OpKind.DELETE or (
                op.kind == Cloud115OpKind.MOVE and op.reason != Cloud115OpReason.REVIEW
            )
            source, before = op.parent_before, op.path_before
            if left and source is not None and before is not None and not self._read_only(before):
                self._emptied[source] = _parent_path(before)
        for file_id in self._reviewed_ids:
            row = await self._repo.cloud115_file(file_id)
            if row is not None and row.effective_number is not None:
                self._reviewed_numbers.add(match_key(row.effective_number))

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
        except OutsideArchive as exc:  # 确认在归档外: 整个停下 (找不到的只算这一项失败)
            self.report.failed += 1
            self.report.note(f"{label}: {exc}")
            raise _Stop(StopReason.OUTSIDE_ARCHIVE) from None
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

    async def run(self, deletes: list[DeleteStep], moves: list[MoveStep]) -> ApplyReport:
        report = self.report
        done = 0
        if not await self.recover():
            report.total = report.remaining = len(deletes) + len(moves)
            return report
        deletes, moves = self._still_wanted(deletes, moves)
        report.total = len(deletes) + len(moves)
        try:
            for step in deletes:
                if not self._budget_left():
                    raise _Stop(StopReason.LIMIT)
                await self._guarded(step.file.path, self._delete(step))
                done += 1
                self._check_streak()
                await self._tick(done, f"已处理 {done} / {report.total}")
            for step in moves:
                if not self._budget_left():
                    raise _Stop(StopReason.LIMIT)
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

    def _still_wanted(
        self, deletes: list[DeleteStep], moves: list[MoveStep]
    ) -> tuple[list[DeleteStep], list[MoveStep]]:
        """重跑时清单是按本批前半段改过的现状重算的: 去掉因本批自己的改动才长出来的项."""
        if self._moving and deletes:
            self.report.note(f"重启前这一批已经做到移动, 现在清单里的 {len(deletes)} 项删除没有执行")
            deletes = []
        if self._deduped and (junk := sum(step.kind == Cloud115PlanKind.JUNK for step in deletes)):
            self.report.note(f"重启前这一批已经删过相同副本, 现在清单里的 {junk} 项垃圾没有删除")
            deletes = [step for step in deletes if step.kind != Cloud115PlanKind.JUNK]
        kept = [
            step
            for step in moves
            if step.kind != Cloud115PlanKind.APPROVED
            or (step.file.id not in self._reviewed_ids and step.file.path not in self._reviewed_paths)
        ]
        if len(kept) != len(moves):
            self.report.note(f"这一批刚放进「待审核」的 {len(moves) - len(kept)} 个文件留在那里, 等看过再通过")
        wanted = [step for step in kept if not self._ahead_of_review(step)]
        if len(wanted) != len(kept):
            self.report.note(f"影片还在「待审核」, {len(kept) - len(wanted)} 个附属文件留在原处, 没有先归档")
        return deletes, wanted

    def _ahead_of_review(self, step: MoveStep) -> bool:
        """附属文件会不会越过还在「待审核」的影片: 影片移走后它在清单里成了单独的字幕."""
        return (
            step.kind != Cloud115PlanKind.REVIEW
            and step.file.category not in FILM_CATEGORIES
            and match_key(step.number) in self._reviewed_numbers
            and not self._scope.reviewing(step.target_path)
        )

    async def place(self, new: MoveStep, old: Sequence[FileRow]) -> str:
        """换包的前一半: 确认旧文件都还在、都没变, 再把已经传到 115 的新包移到位, 返回它所在文件夹的 id.

        已经移过去的 (中断后再来一次) 直接返回. 做不了就抛 ``StepRefused``, 旧文件没动.
        """
        await self.reconcile(self.report.batch)
        with _refusals():
            for row in old:
                self._live(await self._listing(row.parent_id), row.id, name=row.name, size=row.size, sha1=row.sha1)
            folder_id = await self._folder(new.folders)
            if new.file.id not in (await self._listing(folder_id)).by_id:
                await self._move(new)
            return folder_id

    async def folder(self, folders: Sequence[str]) -> str:
        """从根目录逐级找到 (没有就建) 这个文件夹, 返回它的 id."""
        await self.reconcile(self.report.batch)
        return await self._folder(folders)

    async def _folder(self, folders: Sequence[str], reason: Cloud115OpReason = Cloud115OpReason.ORGANIZE) -> str:
        folder_id, path = ROOT_ID, "/"
        for name in folders:
            folder_id = await self._ensure_dir(folder_id, path, name, reason)
            path = child_path(path, name)
        return folder_id

    async def retire(self, old: Sequence[FileRow], reason: Cloud115OpReason, *, pack: FileRow | None = None) -> bool:
        """换包的后一半: 逐个删旧文件, 腾空的文件夹一并删. 已经不在的算删过 (中断后再来一次). 变了的不删, 抛 ``StepRefused``.

        ``pack``: 换包时装着这些内容的新包. 它的钥匙没导出过、又有没确认过的, 一个都不删, 返回 ``False``.
        """
        await self.reconcile(self.report.batch)
        with _refusals():
            present = [row for row in old if row.id in (await self._listing(row.parent_id)).by_id]
            steps = [DeleteStep(reason, row, keeper=pack, in_pack=pack is not None) for row in present]
            cleared = [await self._key_cleared(step) for step in steps]  # 全部记进待确认清单, 不只第一个
            if not all(cleared):
                return False
            for step in steps:
                await self._delete(step)
        with suppress(_Stop):  # 旧文件夹删不掉不要紧
            await self._remove_emptied()
        return True

    async def _key_cleared(self, step: DeleteStep) -> bool:
        """删的是换进新包的原件时 (换包, 或清单里「装在新包里的副本」), 新包的钥匙要导出过或用户确认过."""
        if not step.in_pack and step.kind != Cloud115OpReason.REPACK:
            return True
        if step.keeper is None:  # 不知道新包是哪个: 不删
            raise _Skip("认不出装着它的新包, 没有删")
        return await self._repo.cloud115_key_cleared(step.file, step.keeper.id)

    async def _delete(self, step: DeleteStep) -> None:
        row = step.file
        listing = await self._listing(row.parent_id)
        self._live(listing, row.id, name=row.name, size=row.size, sha1=row.sha1)
        if step.keeper is not None:
            keeper = step.keeper
            kept = (await self._listing(keeper.parent_id)).by_id.get(keeper.id)
            if kept is None or not kept.sha1 or (kept.size, kept.sha1) != (keeper.size, keeper.sha1):
                raise _Skip(f"要留下的那一份 ({keeper.path}) 不在了或内容变了, 这份不删")
        if not await self._key_cleared(step):
            raise _Skip("解密钥匙还没导出, 没有删: 导出钥匙, 或在「原版核实」里确认删除后再整理")
        op = self._op(
            Cloud115OpKind.DELETE,
            Cloud115OpReason(step.kind.value),
            row.id,
            name_before=row.name,
            parent_before=row.parent_id,
            path_before=row.path,
            size=row.size,
            sha1=row.sha1,
        )

        async def apply(_: None) -> None:
            listing.pop(row.id)
            self.report.deleted += 1
            await self._index_done(op, row.id)

        await self.journaled(op, lambda: self._send_delete(row.id, row.parent_id), apply)
        self._emptied[row.parent_id] = _parent_path(row.path)

    async def _ensure_dir(self, parent_id: str, parent_path: str, name: str, reason: Cloud115OpReason) -> str:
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
            op = self._op(
                Cloud115OpKind.MKDIR,
                reason,
                "",
                name_after=name,
                parent_after=parent_id,
                path_after=path,
            )

            async def apply(made: str) -> str:
                listing.add(Entry(id=made, parent_id=parent_id, name=name, is_dir=True))
                self._listings[made] = _Listing([])
                self.report.dirs_created += 1
                await self._index_done(op, made)
                return made

            dir_id = await self.journaled(op, lambda: self._send_mkdir(parent_id, name), apply)
        self._dir_ids[path] = dir_id
        return dir_id

    async def _send_copy(self, row: FileRow, target_id: str, before: set[str]) -> Entry:
        async def find() -> Entry | None:
            entries = (await self._now(target_id)).by_id.values()
            return next((e for e in entries if e.id not in before and _same_content(e, row.size, row.sha1)), None)

        answered = False
        looked = 0

        async def landed() -> Entry | None:
            # 复制重发会多出一份「名字(1)」, 而新文件不一定马上列得到: 同续跑时的核实, 等满时间再看一次才重发.
            nonlocal looked
            waited = WRITE_WAITS[min(looked, len(WRITE_WAITS) - 1)]
            looked += 1
            if (entry := await find()) is not None:
                return entry
            if (short := COPY_SHOWS_WITHIN.total_seconds() - waited) <= 0:
                return None
            await self._sleep(short)
            return await find()

        async def write() -> Entry:
            nonlocal answered
            if not answered:  # 115 应过了、只是之后列目录没应答的, 不再发
                await self._api.copy(row.id, target_id)
                answered = True
            for wait in _COPY_SHOWS_WAITS:  # 115 的应答里没有新文件的 id
                await self._sleep(wait)
                if (entry := await find()) is not None:
                    return entry
            raise _Skip("复制以后目标文件夹里看不到新文件, 下次再核实")

        return await self._sent(write, landed)

    async def _copy(self, step: MoveStep) -> None:
        """复制到 ``step`` 的位置并改成该叫的名字; 原件不动."""
        if step.kind != Cloud115PlanKind.RESTORE_ORIGINALS:
            await self._copy_to(step, Allowance(), Cloud115OpReason.ORGANIZE)
            return
        # 复制回原文件夹是归档外唯一可以新建东西的地方: 只放行通向原位置的这几级, 与自己复制出来的这一个.
        folders = {"/" + "/".join(step.folders[:depth]) for depth in range(1, len(step.folders) + 1)}
        with allow(Allowance(folders=folders)) as allowance:
            await self._copy_to(step, allowance, Cloud115OpReason.RESTORE_ORIGINALS)

    async def _copy_to(self, step: MoveStep, allowance: Allowance, dir_reason: Cloud115OpReason) -> None:
        row = step.file
        reason = Cloud115OpReason(step.kind.value)
        source = await self._listing(row.parent_id)
        self._live(source, row.id, name=row.name, size=row.size, sha1=row.sha1)
        target_id = await self._folder(step.folders, dir_reason)
        target = await self._listing(target_id, fresh=True)
        op = self._op(
            Cloud115OpKind.COPY,
            reason,
            row.id,
            name_before=row.name,
            name_after=step.name,
            parent_before=row.parent_id,
            parent_after=target_id,
            path_before=row.path,
            path_after=step.target_path,
            size=row.size,
            sha1=row.sha1,
        )
        if (there := _adopted(target, row, step.name)) is not None:  # 上次做到一半, 或用户自己放过的
            await self._index_copy(op, there)
            entry = there
            # 归档外的只改我们自己复制出来的 (有复制记录), 用户自己放的不动.
            if entry.name == step.name or (
                self._read_only(step.target_path) and not await self._repo.cloud115_made_by_copy(entry.id)
            ):
                self.report.skipped += 1
                return
        else:
            if target.taken(step.name, by_other_than=""):
                raise _Skip(f"{step.target_path} 已有同名文件")
            before = set(target.by_id)
            made: list[Entry] = []

            async def copied(entry: Entry) -> str:
                target.add(entry)
                made.append(entry)
                self.report.copied += 1
                await self._index_copy(op, entry)
                return entry.id

            await self.journaled(op, lambda: self._send_copy(row, target_id, before), copied)
            entry = made[0]
            if entry.name == step.name:
                return
        allowance.ids.add(entry.id)
        if target.taken(step.name, by_other_than=entry.id):
            raise _Skip(f"{step.target_path} 已有同名文件, 副本没改名")
        folder = _parent_path(step.target_path)
        rename = self._op(
            Cloud115OpKind.RENAME,
            reason,
            entry.id,
            name_before=entry.name,
            name_after=step.name,
            parent_before=target_id,
            path_before=child_path(folder, entry.name),
            path_after=step.target_path,
            size=row.size,
            sha1=row.sha1,
        )

        async def renamed(_: None) -> None:
            target.add(replace(entry, name=step.name))
            self.report.renamed += 1
            await self._index_done(rename, entry.id)

        await self.journaled(rename, lambda: self._send_rename(entry.id, target_id, step.name), renamed)

    async def _move(self, step: MoveStep) -> None:
        if step.copy:
            await self._copy(step)
            return
        row = step.file
        target_id = await self._folder(step.folders)
        source = await self._listing(row.parent_id)
        live = self._live(source, row.id, name=row.name, size=row.size, sha1=row.sha1)
        target = await self._listing(target_id)
        if target.taken(step.name, by_other_than=row.id):
            raise _Skip(f"{step.target_path} 已有同名文件")
        if not self._scope.archived(row.path):
            # 改了名还没移动就被打断的: 归档前叫什么看改名记录.
            origin = await self._repo.cloud115_renamed_from(self.report.batch, row.id)
            await self._repo.cloud115_mark_origin(row.id, origin or row.path)
        source_path = _parent_path(row.path)
        current_path = row.path
        if live.name != step.name:
            if source.taken(step.name, by_other_than=row.id):
                raise _Skip(f"原文件夹里已有叫 {step.name} 的文件, 没改名")
            renamed_path = child_path(source_path, step.name)
            rename = self._op(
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
            live = replace(live, name=step.name)

            async def renamed(_: None) -> None:
                source.add(live)
                self.report.renamed += 1
                await self._index_done(rename, row.id)

            await self.journaled(rename, lambda: self._send_rename(row.id, row.parent_id, step.name), renamed)
            current_path = renamed_path
        if row.parent_id != target_id:
            move = self._op(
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

            async def moved(_: None) -> None:
                source.pop(row.id)
                target.add(replace(live, parent_id=target_id))
                self.report.moved += 1
                await self._index_done(move, row.id)

            await self.journaled(move, lambda: self._send_move(row.id, target_id), moved)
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
        op = self._op(
            Cloud115OpKind.DELETE,
            Cloud115OpReason.EMPTY_DIR,
            dir_id,
            name_before=PurePosixPath(path).name,
            parent_before=parent_id,
            path_before=path,
        )

        async def apply(_: None) -> None:
            self._listings.pop(dir_id, None)
            if parent_id in self._listings:
                self._listings[parent_id].pop(dir_id)
            self.report.dirs_removed += 1
            await self._index_done(op, dir_id)

        await self.journaled(op, lambda: self._send_delete(dir_id, parent_id), apply)

    # --- 撤销 ---

    async def undo(self, batch: int, *, since: datetime | None = None) -> ApplyReport:
        """把批次 ``batch`` 做过的步骤倒序做回去; 已撤销的跳过, 上次撤销失败的再试一次.

        不受每次步数上限约束: 一批本来就是按上限做出来的, 撤到一半停下会留下半批.
        ``since``: 这个撤销任务建立的时刻; 之后撤销掉的是它打断之前做的, 计进结果; 之后试过没成的不再试 (重启不从头再过一遍).
        """
        report = self.report
        report.undo = True
        refresh: dict[str, str] = {}
        done = 0
        try:
            await self.reconcile(noted=False)  # 下面逐条说明本批的
            every = await self._repo.cloud115_ops(batch)
            self._count_undone(every, since)
            ops = [op for op in every if op.status != Cloud115OpStatus.UNDONE]
            report.total = len(ops)
            if touching := [op for op in ops if self._changes_outside(op)]:
                report.unreturned = sum(self._is_file_op(op) for op in touching)
                report.remaining = report.total
                report.refused = (
                    f"复制归档方式下不能撤销这一批: 里面有 {len(touching)} 步要改归档文件夹以外的东西, 一步都没做. "
                    "要把原件放回原处请用「复制回原文件夹」; 或把归档方式临时改回「移动」再撤销"
                )
                report.note(report.refused)
                return report
            # (fork) 撤销就是用户改了主意: 这一批涉及的旧文件以前「不导出钥匙也删」的确认作废
            await self._repo.cloud115_void_confirms(-batch if batch < 0 else None, [op.file_id for op in ops])
            for op in reversed(ops):
                label = op.path_before or op.path_after or op.file_id
                if op.status == Cloud115OpStatus.PENDING:  # 核实不了的: 不猜, 原样留着
                    report.failed += 1
                    report.note(f"{label}: 没搬回; {op.error}")
                    report.unreturned += self._is_file_op(op)
                    done += 1
                    continue
                tried = op.status == Cloud115OpStatus.UNDO_FAILED and _undone_since(op, since)
                if tried and op.kind != Cloud115OpKind.MKDIR:  # 文件夹再看一眼: 里面的可能刚搬走
                    report.skipped += 1
                    report.unreturned += self._is_file_op(op)
                    report.note(op.error or f"{label}: 没搬回")
                    done += 1
                    continue
                problems_before = len(report.problems)
                ok = await self._guarded(label, self._undo_op(op, refresh))
                assert op.id is not None
                if ok:
                    await self._repo.cloud115_op_status(op.id, Cloud115OpStatus.UNDONE)
                else:
                    noted = len(report.problems) > problems_before
                    message = report.problems[-1] if noted else "撤销失败"
                    if self._is_file_op(op):
                        report.unreturned += 1
                        reason = message.removeprefix(f"{label}: ")
                        message = f"{label}: 没搬回, {await self._whereabouts(op)}; 原因: {reason}"
                        if noted:
                            report.problems[-1] = message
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

    def _count_undone(self, ops: Sequence[Cloud115Op], since: datetime | None) -> None:
        report = self.report
        for op in ops:
            if op.status != Cloud115OpStatus.UNDONE:
                continue
            if since is not None and not _undone_since(op, since):
                continue  # 更早的另一个撤销任务做的
            report.steps += 1
            match op.kind:
                case Cloud115OpKind.COPY:
                    report.deleted += 1
                case Cloud115OpKind.DELETE:
                    report.restored += 1
                case Cloud115OpKind.MOVE:
                    report.moved += 1
                case Cloud115OpKind.RENAME:
                    report.renamed += 1
                case Cloud115OpKind.MKDIR:
                    report.dirs_removed += 1

    def _changes_outside(self, op: Cloud115Op) -> bool:
        """撤销这一步要不要改只读位置的东西. 撤销自己的复制、自己建的文件夹, 把移进归档的原件放回去都不算."""
        if op.kind in (Cloud115OpKind.COPY, Cloud115OpKind.MKDIR) or op.reason == Cloud115OpReason.RESTORE_ORIGINALS:
            return False
        if self._puts_back(op):
            return False
        paths = (op.path_before, op.path_after)
        return any(path is not None and self._read_only(path) for path in paths)

    def _puts_back(self, op: Cloud115Op) -> bool:
        """撤销它只是把归档里的原件放回原来的文件夹 (那里有同名的就不放, 已有的东西不动)."""
        return (
            op.kind == Cloud115OpKind.MOVE
            and op.reason != Cloud115OpReason.CLOUD_MOVE  # 传输任务还记着新位置
            and op.path_before is not None
            and op.path_after is not None
            and self._scope.archived(op.path_after)
        )

    @staticmethod
    def _is_file_op(op: Cloud115Op) -> bool:
        """这一步动的是不是文件 (整理前后的文件夹不算「没搬回的文件」)."""
        return op.kind in _FILE_OPS and op.reason != Cloud115OpReason.EMPTY_DIR

    async def _whereabouts(self, op: Cloud115Op) -> str:
        """没搬回的文件现在在哪 (现查)."""
        try:
            if op.kind == Cloud115OpKind.DELETE:
                found = await self._drive.recycled(op)
                return "现在在 115 回收站" if found is not None else "现在在哪查不到 (回收站里没有)"
            entries = await self._drive.entries(op.parent_after or op.parent_before)
        except Cloud115Error:
            return "现在在哪没能核实"
        entry = entries.get(op.file_id) if entries is not None else None
        if entry is None or op.path_after is None:
            return f"现在在哪查不到 (整理后在 {op.path_after or op.path_before})"
        return f"现在在 {child_path(_parent_path(op.path_after), entry.name)}"

    async def _undo_op(self, op: Cloud115Op, refresh: dict[str, str]) -> None:
        ours = op.kind == Cloud115OpKind.MKDIR or op.reason == Cloud115OpReason.RESTORE_ORIGINALS
        if ours:  # 撤销自己建的文件夹、复制回去的文件: 只放行这一个
            with allow(Allowance(ids={op.file_id})):
                await self._undo_one(op, refresh)
        elif self._puts_back(op) and op.path_before is not None:
            folder = _parent_path(op.path_before)
            try:
                with allow(Allowance(folders={folder})):  # 只放行放进原来的那一个文件夹
                    await self._undo_one(op, refresh)
            except OutsideArchive as exc:  # 只有这一个放不回去, 别的照做
                raise _Skip(f"它或原来的文件夹改过名、挪过地方 ({exc})") from exc
        else:
            await self._undo_one(op, refresh)

    async def _undo_one(self, op: Cloud115Op, refresh: dict[str, str]) -> None:
        if op.kind == Cloud115OpKind.COPY:
            await self._undo_copy(op)
        elif op.kind == Cloud115OpKind.DELETE:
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

    async def _restore(self, op: Cloud115Op) -> None:
        item = await self._drive.recycled(op)
        if item is None or item.file_id is None:  # 回收站没给 id 时按名字大小认, 先看原处
            entries = await self._drive.entries(op.parent_before)
            if entries is not None and op.file_id in entries:
                return  # 已经在原处 (上次撤到一半停下, 或自己还原过)
        if item is None:
            raise _Skip("回收站里认不出它 (可能已被清空或过期)")
        archived = op.path_before is not None and self._scope.archived(op.path_before)
        with allow(Allowance(restore=archived)):
            await self._api.restore(item.recycle_id)
        self._drive.forget_recycled(item)
        if op.parent_before is not None:
            self._listings.pop(op.parent_before, None)
        self.report.restored += 1
        self.report.steps += 1

    async def _undo_copy(self, op: Cloud115Op) -> None:
        """副本删进回收站. 变过的、或原件已经不在的 (删了就一份也没有了) 不删."""
        if op.parent_after is None or op.parent_before is None:
            raise _Skip("记录不完整")
        try:
            here = await self._listing(op.parent_after)
        except Rejected:
            here = _Listing([])
        live = here.by_id.get(op.file_id)
        if live is None:
            # 上次撤销删了副本、还没记成已撤销就断了: 回收站里有它就算撤完.
            if (item := await self._drive.recycled(op, copy=True)) is None:
                raise _Skip("副本已不在整理后的位置")
            self._drive.forget_recycled(item)
            await self._copy_removed(op)
            return
        if not _same_content(live, op.size, op.sha1):
            raise _Skip("副本的内容变了, 没删")
        originals = await self._drive.entries(op.parent_before)
        if originals is None or not any(
            e.id != op.file_id and _same_content(e, op.size, op.sha1) for e in originals.values()
        ):
            raise _Skip("原件已经不在原来的文件夹里, 副本留着")
        await self._send_delete(op.file_id, op.parent_after)
        here.pop(op.file_id)
        await self._copy_removed(op)

    async def _copy_removed(self, op: Cloud115Op) -> None:
        self.report.deleted += 1
        self.report.steps += 1
        await self._repo.cloud115_index_remove([op.file_id])
        await self._repo.cloud115_forget_mark(op.file_id, drop=True)  # (fork, Q627) 副本的标记是复制时写的

    async def _forget_mark(self, op: Cloud115Op, path: str) -> None:
        """(fork, Q627) 移回去以后去掉移动时记的归档标记. 换包移过去的是本软件的新包, 整行去掉."""
        if op.reason == Cloud115OpReason.REPACK:
            await self._repo.cloud115_forget_mark(op.file_id, drop=True)
        elif not self._scope.archived(path):
            await self._repo.cloud115_forget_mark(op.file_id, drop=False)

    async def _undo_move(self, op: Cloud115Op) -> None:
        if op.parent_after is None or op.parent_before is None or op.path_before is None:
            raise _Skip("记录不完整")
        try:
            here = await self._listing(op.parent_after)
        except Rejected:
            here = _Listing([])
        live = here.by_id.get(op.file_id)
        if live is None:
            entries = await self._drive.entries(op.parent_before)
            if entries is None or (back_already := entries.get(op.file_id)) is None:
                raise _Skip("文件已不在整理后的位置")
            path = child_path(_parent_path(op.path_before), back_already.name)
            await self._repo.cloud115_index_moved(  # 上次撤到一半停下: 已经在原处
                op.file_id, parent_id=op.parent_before, name=back_already.name, path=path
            )
            await self._forget_mark(op, path)
            return
        try:
            back = await self._listing(op.parent_before)
            if not back.taken(live.name, by_other_than=op.file_id) and self._puts_back(op):
                # 115 移动时直接覆盖同名的, 找不回: 一批要做几小时, 动手前再看一眼.
                back = await self._listing(op.parent_before, fresh=True)
        except Rejected as exc:
            raise _Skip("原来的文件夹已不在") from exc
        if back.taken(live.name, by_other_than=op.file_id):
            raise _Skip(f"原来的文件夹里已有叫 {live.name} 的文件")
        await self._send_move(op.file_id, op.parent_before)
        here.pop(op.file_id)
        back.add(replace(live, parent_id=op.parent_before))
        self.report.moved += 1
        self.report.steps += 1
        path = child_path(_parent_path(op.path_before), live.name)
        await self._repo.cloud115_index_moved(op.file_id, parent_id=op.parent_before, name=live.name, path=path)
        await self._forget_mark(op, path)

    async def _undo_rename(self, op: Cloud115Op) -> None:
        if op.name_before is None or op.name_after is None:
            raise _Skip("记录不完整")
        row = await self._repo.cloud115_file(op.file_id)
        parent_id = row.parent_id if row is not None else op.parent_before
        if parent_id is None:
            raise _Skip("找不到文件所在的文件夹")
        listing = await self._listing(parent_id)
        live = listing.by_id.get(op.file_id)
        if live is None and op.parent_before is not None and op.parent_before != parent_id:
            parent_id = op.parent_before  # 索引还停在移回去之前
            listing = await self._listing(parent_id)
            live = listing.by_id.get(op.file_id)
        if live is None:
            raise _Skip("文件已不在原位置")
        if live.name == op.name_before:
            return  # 已经改回来了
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
