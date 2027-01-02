"""(fork) 撤掉片长待审后没排上的补排整理: 记下文件 id (随数据目录存盘), 稍后再排. 排队逻辑在 ``duration_review``."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path

import structlog

from .. import failures

logger = structlog.get_logger()

STATE_NAME = "organize_release_retry.json"
DELAYS_S: tuple[float, ...] = (60.0, 300.0, 900.0, 3600.0)
_KEY = "organize_release"

_path: Path | None = None
_pending: set[int] = set()
_task: asyncio.Task[None] | None = None


def configure(data_dir: Path | None) -> None:
    """接上存盘位置并读回上次留下的清单; ``None`` 只放内存."""
    global _path  # noqa: PLW0603 进程级的重试状态, 同一时间只留一个任务
    _path = None if data_dir is None else data_dir / STATE_NAME
    _pending.clear()
    if _path is None:
        return
    try:
        _pending.update(int(i) for i in json.loads(_path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("organize release retry state unreadable", path=str(_path), error=str(exc))
        failures.note(_KEY + "_state", "没排上的整理清单读不出", exc, threshold=1, hint="请手动整理没排上的文件")


def pending() -> list[int]:
    return sorted(_pending)


def remember(ids: Iterable[int]) -> None:
    _pending.update(ids)
    _save()


def forget(ids: Iterable[int]) -> None:
    _pending.difference_update(ids)
    _save()
    if not _pending:
        failures.ok(_KEY)


def report(error: BaseException) -> None:
    failures.note(
        _KEY,
        f"片长待审撤掉后有 {len(_pending)} 个文件没排上整理",
        error,
        threshold=1,
        hint="稍后和下次启动会自动再排",
    )


def _save() -> None:
    if _path is None:
        return
    try:
        _path.write_text(json.dumps(pending()), encoding="utf-8")
    except OSError as exc:  # 内存里还有, 本次运行照样再排; 重启后会丢
        logger.warning("organize release retry state not saved", path=str(_path), error=str(exc))


def schedule(retry: Callable[[], Awaitable[object]]) -> None:
    """按 ``DELAYS_S`` 在后台再试, 清单空了就停; 已经有一个在等时不另起."""
    global _task  # noqa: PLW0603 进程级的重试状态, 同一时间只留一个任务
    if _task is not None and not _task.done():
        return

    async def run() -> None:
        for delay in DELAYS_S:
            await asyncio.sleep(delay)
            if not _pending:
                return
            await retry()

    _task = asyncio.create_task(run())
