"""运行外部程序: 卡住的结束掉, 有进展的不打扰."""

from __future__ import annotations

import asyncio
import sys
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from amane.concurrency import detached
from amane.concurrency.detached import Stalled, within
from amane.transcode import process
from amane.transcode.encoder import frame_in
from amane.transcode.process import ToolFailed, ToolStalled, run_tool

from .conftest import Unkillable

if TYPE_CHECKING:
    import threading
    from pathlib import Path

pytestmark = pytest.mark.asyncio(loop_scope="function")

_STEP = "import time\nfor n in range({count}):\n print('frame=' + str({frame}), 'speed=' + str(n), sep='\\n', flush=True)\n time.sleep(0.1)"


def _script(count: int, frame: str) -> list[str]:
    return [sys.executable, "-c", _STEP.format(count=count, frame=frame)]


@pytest.mark.parametrize(
    ("frame", "stuck"),
    [("n", False), ("min(n, 3)", True)],
    ids=["帧数一直在涨", "照样输出, 帧数不再变"],
)
async def test_ends_a_program_without_progress(frame: str, stuck: bool) -> None:
    last = -1

    def note(line: str) -> bool:
        nonlocal last
        now = frame_in(line)
        if now is None or now == last:
            return False
        last = now
        return True

    started = time.monotonic()
    if stuck:
        with pytest.raises(ToolFailed, match="没有进展"):
            await run_tool(_script(1200, frame), on_line=note, patience=5)
        assert time.monotonic() - started < 60, "没有等它自己结束"
        assert last == 3
    else:
        await run_tool(_script(70, frame), on_line=note, patience=5)
        assert last == 69


async def test_a_silent_program_has_a_limit_too(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process, "_SILENT_PATIENCE_S", 0.6)
    with pytest.raises(ToolFailed, match="没有进展"):
        await run_tool([sys.executable, "-c", "import time; time.sleep(60)"])


def _unkillable(monkeypatch: pytest.MonkeyPatch, release: threading.Event) -> Unkillable:
    proc = Unkillable(release)
    monkeypatch.setattr(process.subprocess, "Popen", proc)
    monkeypatch.setattr(process, "_LEAVE_S", 0.2)
    return proc


async def test_leaves_a_program_that_cannot_be_ended(monkeypatch: pytest.MonkeyPatch, hang: threading.Event) -> None:
    real = process.subprocess.Popen
    proc = _unkillable(monkeypatch, hang)
    started = time.monotonic()
    with pytest.raises(ToolStalled, match=r"没有进展.*放下") as caught:
        await run_tool(["ffmpeg"], patience=0.4)
    assert time.monotonic() - started < 8 and proc.killed.is_set() and caught.value.abandoned
    monkeypatch.setattr(process.subprocess, "Popen", real)
    assert (await run_tool([sys.executable, "-c", "print('next')"]))[0].strip() == "next", "下一个照常"


async def test_cancel_does_not_wait_for_a_program_that_cannot_be_ended(
    monkeypatch: pytest.MonkeyPatch, hang: threading.Event
) -> None:
    proc = _unkillable(monkeypatch, hang)
    task = asyncio.create_task(run_tool(["ffmpeg"]))
    await asyncio.sleep(0.2)
    started = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - started < 8 and proc.killed.is_set()


async def test_a_drive_is_asked_once_until_it_answers(tmp_path: Path, hang: threading.Event) -> None:
    with pytest.raises(Stalled):
        await within(hang.wait, path=tmp_path, patience=0.2)
    asked: list[int] = []
    with pytest.raises(Stalled):
        await within(lambda: asked.append(1), path=tmp_path)
    assert not asked, "上一次还没返回时不再开线程"
    hang.set()
    for _ in range(500):
        if all(event.is_set() for events in detached._ABANDONED.values() for event in events):
            break
        await asyncio.sleep(0.01)
    await within(lambda: asked.append(1), path=tmp_path)
    assert asked == [1]


async def test_a_read_that_never_returns_does_not_condemn_the_drive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hang: threading.Event
) -> None:
    """过一阵放一次新的读取去试, 盘答了就照常用."""
    with pytest.raises(Stalled):
        await within(hang.wait, path=tmp_path, patience=0.2)
    with pytest.raises(Stalled):
        await within(lambda: 1, path=tmp_path)
    later = time.monotonic() + 601
    monkeypatch.setattr(detached.time, "monotonic", lambda: later)
    assert await within(lambda: 1, path=tmp_path) == 1
    monkeypatch.undo()
    assert await within(lambda: 2, path=tmp_path) == 2


async def test_a_drive_with_many_stuck_reads_is_still_tried_now_and_then(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hang: threading.Event
) -> None:
    """不返回的满了也不永久拒绝整个盘: 每小时放一次; 到绝对上限才不再放."""
    now = [time.monotonic()]
    monkeypatch.setattr(detached, "time", SimpleNamespace(monotonic=lambda: now[0]))  # 不动事件循环的钟
    monkeypatch.setattr(detached, "_HARD_MAX", detached._MAX_STUCK + 2)

    async def stick() -> None:
        with pytest.raises(Stalled):
            await within(hang.wait, path=tmp_path, patience=0.1)

    for _ in range(detached._MAX_STUCK):
        await stick()
        now[0] += 601
    with pytest.raises(Stalled):
        await within(lambda: 1, path=tmp_path)
    now[0] += 3600
    assert await within(lambda: 1, path=tmp_path) == 1
    for _ in range(2):
        await stick()
        now[0] += 3601
    with pytest.raises(Stalled):
        await within(lambda: 1, path=tmp_path)
