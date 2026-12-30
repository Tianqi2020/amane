"""RC1 G07-15: 「接着替换」常驻循环反复出意外异常, 要往外说."""

# ruff: noqa: F811

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

from amane import failures
from amane.app.alerts import AlertBoard
from amane.db.transcode_models import TurnStage
from amane.transcode import follow
from amane.transcode.follow import Follower
from amane.transcode.records import turn_of
from tests.transcode.test_replace import Shelf, shelf  # noqa: F401

pytestmark = pytest.mark.asyncio(loop_scope="function")


@pytest.fixture
def board() -> Iterator[AlertBoard]:
    made = AlertBoard()
    failures.bind(made)
    yield made
    failures.bind(None)


async def test_one_job_failing_every_round_is_reported(
    shelf: Shelf, board: AlertBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    shelf.hot.transcode.upload_replaced = True
    job = await shelf.job(match_key="abc-123")
    await shelf.replace(job)
    assert await shelf.repo.change_transcode_turn(job.id or 0, frm=(TurnStage.SAVED,), stage=TurnStage.ARCHIVED)
    calls: list[int] = []

    async def broken(_self: Follower, _job: Any) -> None:
        calls.append(1)
        raise RuntimeError("boom")

    monkeypatch.setattr(Follower, "_submit", broken)
    follower = Follower(shelf.repo, lambda: shelf.hot, alerts=board)
    for _ in range(20):
        await follower.step()

    assert len(calls) == 20
    problem = turn_of(await shelf.now(job)).problem
    assert board.items() or problem, "连续 20 轮出错, 告警栏和这一件的 problem 都是空的"


async def test_the_whole_round_failing_every_time_is_reported(
    repo: Any, board: AlertBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    enough = asyncio.Event()

    async def broken(_self: Follower) -> None:
        calls.append(1)
        if len(calls) >= 20:
            enough.set()
        raise RuntimeError("boom")

    monkeypatch.setattr(Follower, "step", broken)
    monkeypatch.setattr(follow, "_EVERY_S", 0)
    follower = Follower(repo, lambda: None, alerts=board)  # type: ignore[arg-type,return-value]
    follower.start()
    try:
        async with asyncio.timeout(20):
            await enough.wait()
    finally:
        await follower.aclose()

    assert board.items(), "整轮连续 20 次出错, 告警栏是空的"
