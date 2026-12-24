"""(fork) 「完成但有问题」: 任务里某一步没做成要进任务结果; 不在任务里时进告警栏."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from amane import failures, task_issues
from amane.app.alerts import AlertBoard
from amane.handlers.file import LibraryImagePlacer
from amane.handlers.protocol import TaskResult
from amane.media.images import crop_poster
from amane.media.video_probe import media_report
from amane.task_warnings import RESULT_KEY


class _Handler:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path

    async def handle(self, _payload: object) -> TaskResult[Any]:
        broken = self.tmp_path / "TEST-001-thumb.jpg"
        broken.write_bytes(b"not an image")
        for _ in range(2):
            await asyncio.to_thread(
                crop_poster, broken, self.tmp_path / "poster.jpg", poster_ratio=0.7, jpeg_quality=90
            )
        LibraryImagePlacer._legacy_readable(self.tmp_path / "gone.jpg")
        media_report(self.tmp_path / "gone.mp4", "gone.mp4")
        return TaskResult(True, result={})


@pytest.mark.asyncio
async def test_step_problems_land_in_task_result(tmp_path: Path) -> None:
    result = await task_issues.run_collecting(_Handler(tmp_path), {})  # type: ignore[arg-type]

    assert result.success
    items = {(w.step, w.subject): w.count for w in result.warnings}
    assert items == {
        ("裁海报", "TEST-001-thumb.jpg"): 2,
        ("读旧文件", "gone.jpg"): 1,
        ("生成 MediaInfo 报告", "gone.mp4"): 1,
    }
    dumped = result.as_dict()
    assert dumped is not None
    assert len(dumped[RESULT_KEY]) == 3


@pytest.mark.asyncio
async def test_clean_task_has_no_warnings() -> None:
    async def handle(_payload: object) -> TaskResult[Any]:
        return TaskResult(True, result={"a": 1})

    result = await task_issues.run_collecting(SimpleNamespace(handle=handle), {})  # type: ignore[arg-type]
    assert result.as_dict() == {"a": 1}


def test_outside_a_task_it_goes_to_the_board() -> None:
    board = AlertBoard()
    failures.bind(board)
    for _ in range(3):
        task_issues.warn("某一步", "对象", OSError("x"))
    assert [a.params["title"] for a in board.items()] == ["某一步一直没做成"]
    failures.bind(None)
