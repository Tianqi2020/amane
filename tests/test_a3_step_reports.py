"""(fork) 各处接线: 读不到不当「没有」, 做到一半的动作要说出来, 真实原因不被换说法."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from amane import failures, task_issues
from amane.app.alerts import AlertBoard
from amane.enums import ForumWindowMode
from amane.forum import offscreen
from amane.handlers import legacy_cleanup
from amane.handlers.protocol import TaskResult
from amane.library import discard_export, fsops
from amane.media import nfo_backup
from amane.organize import legacy_assets
from amane.performer_flag import service as performer_service
from amane.scheduler.service import SchedulerService


@pytest.fixture
def board():
    board = AlertBoard()
    failures.bind(board)
    yield board
    failures.bind(None)


def _denied(*_args: object, **_kwargs: object) -> Any:
    raise PermissionError("denied")


async def _collect(body: Any) -> TaskResult[Any]:
    class _Handler:
        async def handle(self, _payload: object) -> TaskResult[Any]:
            await body()
            return TaskResult(True, result={})

    return await task_issues.run_collecting(_Handler(), {})  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_unreadable_listing_is_not_an_empty_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    images = tmp_path / "pics"
    images.mkdir()
    monkeypatch.setattr(Path, "iterdir", _denied)

    async def body() -> None:
        assert legacy_assets._images_in(images, None) == []
        lookup = nfo_backup.locate_beside_video(tmp_path / "TEST-001.mp4", tmp_path / "TEST-001.nfo", lambda _p: True)
        assert lookup is nfo_backup.NfoLookup.UNREADABLE

    result = await _collect(body)
    assert [w.subject for w in result.warnings] == ["pics"]


@pytest.mark.asyncio
async def test_missing_listing_stays_quiet(tmp_path: Path) -> None:
    async def body() -> None:
        assert legacy_assets._images_in(tmp_path / "none", None) == []
        assert await legacy_cleanup._read_worklog(tmp_path / "none.csv") == []
        lookup = nfo_backup.locate_beside_video(tmp_path / "a" / "v.mp4", tmp_path / "a" / "v.nfo", lambda _p: True)
        assert lookup is nfo_backup.NfoLookup.NONE

    assert (await _collect(body)).warnings == []


@pytest.mark.asyncio
async def test_unreadable_r18_does_not_replace_judgement(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_args: object) -> Any:
        raise OSError("db down")

    monkeypatch.setattr(performer_service, "lookup_by_names", broken)
    with pytest.raises(RuntimeError, match="原判定不变"):
        await performer_service._r18_for(object(), ["name"])  # type: ignore[arg-type]
    assert await performer_service._r18_for(None, ["name"]) == {}


@pytest.mark.asyncio
async def test_partial_file_left_behind_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "unlink", _denied)

    async def body() -> None:
        fsops._discard_partial(tmp_path / "half.bin")

    assert [w.subject for w in (await _collect(body)).warnings] == ["half.bin"]


def test_lost_file_event_goes_to_board(board: AlertBoard) -> None:
    async def noop() -> None:
        return None

    SchedulerService._schedule_async(object(), noop())  # type: ignore[arg-type]
    assert [a.severity for a in board.items()] == ["error"]


def test_desktop_probe_error_names_the_real_reason(board: AlertBoard) -> None:
    def probe() -> Any:
        raise OSError("probe broken")

    reason = offscreen.launch_blocker(ForumWindowMode.OFFSCREEN, 5, platform="win32", state=probe)
    assert reason is offscreen.StopReason.USER_ACTIVE
    assert "probe broken" in board.items()[0].params["reason"]


def test_key_temp_dir_that_stays_is_reported(
    board: AlertBoard, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "amane-export-1-abc").mkdir()
    monkeypatch.setattr(discard_export.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(discard_export.shutil, "rmtree", _denied)

    assert discard_export.sweep_leftovers(lambda _pid: False) == 0
    assert len(board.items()) == 1
