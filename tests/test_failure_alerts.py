"""(fork) 出错告警公用件与接线抽查: 连续失败才报、成功即消失、同一件事只占一条."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from amane import failures
from amane.app.alerts import AlertBoard
from amane.app.runtime import AppRuntime
from amane.app.series_backfill import backfill_series_state
from amane.config import HotSettings, RatingConfig
from amane.handlers.file import _record_organize_history
from amane.library.recycle import write_ignore_file
from amane.net.site_session import SessionStore
from amane.scheduler.interactive import align_queued_priorities
from amane.scheduler.post_batch_dedup import chain_after


@pytest.fixture
def board():
    board = AlertBoard()
    failures.bind(board)
    yield board
    failures.bind(None)


def _keys(board: AlertBoard) -> list[str]:
    return [a.key.split(":", 1)[1] for a in board.items()]


async def _boom(*_args: object, **_kwargs: object) -> Any:
    raise RuntimeError("database is locked")


def test_alert_after_repeated_failures_and_gone_after_success(board: AlertBoard) -> None:
    changes: list[int] = []
    board.on_change = lambda: changes.append(1)
    for _ in range(2):
        failures.note("job", "某件事没做成", OSError("x"))
    assert board.items() == []
    for _ in range(5):
        failures.note("job", "某件事没做成", OSError("x"))
    assert _keys(board) == ["job"]
    assert len(changes) == 1  # 同一件事不刷屏
    failures.ok("job")
    assert board.items() == []
    failures.note("job", "某件事没做成", OSError("x"))  # 成功过就重新数
    assert board.items() == []


@pytest.mark.asyncio
async def test_background_actions_report(board: AlertBoard) -> None:  # G1
    repo = SimpleNamespace(recompute_ratings=_boom, duration_facts=_boom)
    await AppRuntime._recompute_ratings(SimpleNamespace(repo=repo, _recompute_ratings=_boom), RatingConfig())  # type: ignore[arg-type]
    assert _keys(board) == ["rating_recompute"]

    async def refresh(_ids: object) -> None:
        return None

    run = chain_after(refresh, _boom, closing=lambda: False)
    for _ in range(3):
        await run([1])
    assert "post_batch_chain" in _keys(board)


@pytest.mark.asyncio
async def test_startup_steps_report_at_once(board: AlertBoard) -> None:  # G2
    hot = HotSettings()
    hot.worker.interactive_priority = 0
    await align_queued_priorities(SimpleNamespace(align_interactive_priority=_boom), hot)  # type: ignore[arg-type]
    await backfill_series_state(SimpleNamespace(backfill_series_activation=_boom))  # type: ignore[arg-type]
    assert sorted(_keys(board)) == ["startup:priority_align", "startup:series_state"]
    assert all(a.params["hint"] == failures.NEXT_START for a in board.items())


@pytest.mark.asyncio
async def test_side_records_report(board: AlertBoard, tmp_path: Any) -> None:  # G4
    media = SimpleNamespace(id=1, metadata_id=1, number="TEST-001", library_id=1, path="a.mp4")
    repo = SimpleNamespace(add_organize_history=_boom)
    for _ in range(3):
        await _record_organize_history(repo, media, tmp_path / "b.mp4", None)  # type: ignore[arg-type]
        write_ignore_file(tmp_path / "gone" / "trash")

    def broken(_site: str, _lost: bool) -> None:
        raise RuntimeError("listener")

    store = SessionStore(None)
    store.on_login_state = broken
    for _ in range(3):
        store._notify("site", lost=True)
    assert sorted(_keys(board)) == ["login_notify", "organize_history", "trash_ignore_marker"]

    write_ignore_file(tmp_path)  # 写成了: 告警消失
    assert "trash_ignore_marker" not in _keys(board)
