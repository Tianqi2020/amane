"""运行外部程序: 卡住的结束掉, 有进展的不打扰."""

from __future__ import annotations

import sys
import time

import pytest

from amane.transcode import process
from amane.transcode.encoder import frame_in
from amane.transcode.process import ToolFailed, run_tool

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
            await run_tool(_script(600, frame), on_line=note, patience=1.5)
        assert time.monotonic() - started < 30, "没有等它自己结束"
        assert last == 3
    else:
        await run_tool(_script(30, frame), on_line=note, patience=1.5)
        assert last == 29


async def test_a_silent_program_has_a_limit_too(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process, "_SILENT_PATIENCE_S", 0.6)
    with pytest.raises(ToolFailed, match="没有进展"):
        await run_tool([sys.executable, "-c", "import time; time.sleep(60)"])
