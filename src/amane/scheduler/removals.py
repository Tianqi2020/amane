"""(fork) 监控报告的删除: 先核对磁盘再删行, 核对不了的留着重查.

监控事件只说明「看不到了」. 判定规则见 ``handlers/missing_files.py``; 读不到或数量异常的路径留在这里定期重查,
文件回来即放弃, 确认不在且数量回到上限以内才删. 待核对的路径只在内存里, 重启后由库扫描的移除模式处理.
"""

import asyncio
import contextlib
import time
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import PurePath
from typing import TYPE_CHECKING

import structlog

from .. import failures  # (fork)
from ..handlers.missing_files import HoldReason, MissingVerdict, RemovalBasis, judge_missing, removal_limit
from ..handlers.scrape import alert_sink
from ..library.watch_suspension import get_watch_suspension
from ..utils.path import path_key

if TYPE_CHECKING:
    from ..db.models import Library, MediaFile
    from ..db.repository import Repository

logger = structlog.get_logger()

MISSING_FILES_HELD_ALERT = "missing_files_held"
"""系统告警 code: 消失的文件数量异常, 登记没有删除; key 按库区分.

``params = {"library", "count", "reason"}``, ``reason`` 为 ``mass`` 或 ``empty_root``."""

SETTLE_SECONDS = 1.0
"""收到事件后等这么久再核对: 同一批里的移动先改好路径, 不会被当成删除."""
RECHECK_MIN_SECONDS = 60.0
RECHECK_MAX_SECONDS = 900.0
"""重查间隔每次翻倍, 到此封顶: 大批路径长期挂起时, 每次重查都要逐个访问网络盘."""
RECENT_WINDOW_SECONDS = 600.0
"""分批到达的删除合并计数的窗口: 原生事件逐条到达, 每批都在上限以内也可能合起来是整个目录掉线."""


@dataclass(slots=True)
class _Pending:
    paths: set[str] = field(default_factory=set)
    checking: set[str] = field(default_factory=set)
    """正在核对的一批."""
    due: float = 0.0
    recheck: float = RECHECK_MIN_SECONDS
    held: dict[str, int] = field(default_factory=dict)
    """上次核对留下的行数, 按原因分; 有变化才写日志."""


class RemovalQueue:
    def __init__(
        self,
        repo: Repository,
        delete: Callable[[MediaFile], Awaitable[bool]],
        on_present: Callable[[Library, list[MediaFile]], Awaitable[None]],
        moves_applied: Callable[[], Awaitable[None]],
        *,
        settle_seconds: float = SETTLE_SECONDS,
        recheck_seconds: float = RECHECK_MIN_SECONDS,
    ) -> None:
        self._repo = repo
        self._delete = delete
        self._on_present = on_present
        # 等已收到的移动改完路径: 逐个改比防抖慢时, 还没改到的行看上去就是「不在了」.
        self._moves_applied = moves_applied
        self._settle_seconds = settle_seconds
        self._recheck_seconds = recheck_seconds
        self._pending: dict[int, _Pending] = {}
        self._recent: dict[int, deque[tuple[float, int]]] = {}
        self._worker: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()

    def submit(self, library_id: int, path: str | PurePath) -> None:
        """登记一条待核对的路径 (文件或目录). 须在事件循环里调用."""
        entry = self._pending.setdefault(library_id, _Pending(recheck=self._recheck_seconds))
        entry.paths.add(str(path))
        entry.recheck = self._recheck_seconds
        entry.due = time.monotonic() + self._settle_seconds
        self._wake.set()
        if self._worker is None or self._worker.done():
            self._worker = asyncio.get_running_loop().create_task(self._run())

    def forget(self, library_id: int) -> None:
        """库已移除或不再监控."""
        self._pending.pop(library_id, None)
        self._recent.pop(library_id, None)
        self._clear_alert(library_id)
        failures.ok(f"removals:{library_id}")  # (fork)

    def waiting(self, library_id: int) -> set[str]:
        entry = self._pending.get(library_id)
        return entry.paths | entry.checking if entry is not None else set()

    async def stop(self) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker
        self._pending.clear()

    async def _run(self) -> None:
        while self._pending:
            now = time.monotonic()
            due = [library_id for library_id, entry in self._pending.items() if entry.due <= now]
            if not due:
                self._wake.clear()
                delay = min(entry.due for entry in self._pending.values()) - now
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), delay)
                continue
            for library_id in due:
                await self._settle(library_id)

    async def _settle(self, library_id: int) -> None:
        entry = self._pending.get(library_id)
        if entry is None:
            return
        batch, entry.paths = entry.paths, set()
        entry.checking = batch
        try:
            kept, held = await self._check(library_id, batch)
        except Exception as exc:
            logger.exception("missing file check failed, will retry", library_id=library_id)
            kept, held = batch, entry.held
            error = exc
        else:
            error = None
        entry.checking = set()
        if self._pending.get(library_id) is not entry:
            return  # 核对期间库被移除
        if error is None:  # (fork)
            failures.ok(f"removals:{library_id}")
        else:
            failures.note(f"removals:{library_id}", "移走文件的核对一直失败, 库里可能还列着已经不在的文件", error)
        entry.paths |= kept
        if not entry.paths:
            del self._pending[library_id]
            return
        if kept:
            entry.held = held
            # 核对期间又收到的事件已把 due 设好, 不推迟.
            if entry.due <= time.monotonic():
                entry.due = time.monotonic() + entry.recheck
                entry.recheck = min(entry.recheck * 2, RECHECK_MAX_SECONDS)

    async def _check(self, library_id: int, batch: set[str]) -> tuple[set[str], dict[str, int]]:
        """核对一批路径并删掉确认不在的行; 返回须继续等待的路径与各原因的行数.

        已搁置的与新到的一起判断: 掉线的目录分批报上来时, 后到的几条单看都在上限以内.
        """
        library = await self._repo.get_library(library_id)
        if library is None:
            self._clear_alert(library_id)
            return set(), {}
        await self._moves_applied()
        rows = await self._repo.list_media_files(library_id=library_id, limit=None)
        targets = await asyncio.to_thread(_covered_rows, rows, batch)
        suspension = get_watch_suspension()
        targets = [media for media in targets if not suspension.is_suspended(media.path)]
        if not targets:
            self._clear_alert(library_id)
            return set(), {}

        verdict = await judge_missing(
            library,
            targets,
            total=len(rows),
            basis=RemovalBasis.REPORTED,
            recently_removed=self._recently_removed(library_id),
        )
        removed = 0
        for media in verdict.removable:
            # 按行删, 不按路径再查一次: 核对期间可能有别的文件移到了这个路径.
            removed += await self._delete(media)
        if removed:
            self._recent.setdefault(library_id, deque()).append((time.monotonic(), removed))
        if verdict.present:
            logger.info(
                "file removal ignored, still on disk",
                library_id=library_id,
                count=len(verdict.present),
                sample=[media.path for media in verdict.present[:3]],
            )
            await self._on_present(library, verdict.present)
        held = {reason: len(verdict.held_by[HoldReason(reason)]) for reason in verdict.reasons}
        self._report(library, verdict, held, total=len(rows))
        return {media.path for media in verdict.held}, held

    def _report(self, library: Library, verdict: MissingVerdict, held: dict[str, int], *, total: int) -> None:
        assert library.id is not None
        entry = self._pending.get(library.id)
        previous = entry.held if entry is not None else {}
        if held and previous != held:
            logger.warning(
                "missing files kept in db",
                library_id=library.id,
                library=library.name,
                held=held,
                total=total,
                limit=removal_limit(total),
            )
        elif not held and previous:
            logger.info("held missing files settled", library_id=library.id, previously_held=previous)
        # 读不到的等恢复即可, 不必提醒; 数量异常的只有用户知道是不是自己删的.
        for reason in (HoldReason.EMPTY_ROOT, HoldReason.MASS):
            if (rows := verdict.held_by.get(reason)) and (sink := alert_sink()) is not None:
                sink.raise_alert(
                    _alert_key(library.id),
                    MISSING_FILES_HELD_ALERT,
                    "warning",
                    library=library.name,
                    count=str(len(rows)),
                    reason=reason.value,
                )
                return
        self._clear_alert(library.id)

    def _recently_removed(self, library_id: int) -> int:
        recent = self._recent.get(library_id)
        if recent is None:
            return 0
        horizon = time.monotonic() - RECENT_WINDOW_SECONDS
        while recent and recent[0][0] < horizon:
            recent.popleft()
        return sum(count for _, count in recent)

    @staticmethod
    def _clear_alert(library_id: int) -> None:
        if (sink := alert_sink()) is not None:
            sink.clear(_alert_key(library_id))


def _alert_key(library_id: int) -> str:
    return f"{MISSING_FILES_HELD_ALERT}:{library_id}"


def _covered_rows(rows: Sequence[MediaFile], batch: set[str]) -> list[MediaFile]:
    """路径等于 ``batch`` 某一项或在其下的行. 逐级查集合: 行数与事件数都可能上万, 不能两两比较."""
    keys = {path_key(path) for path in batch}

    def covered(path: str) -> bool:
        key = PurePath(path_key(path))
        return str(key) in keys or any(str(parent) in keys for parent in key.parents)

    return [media for media in rows if covered(media.path)]
