"""公共连接: 几处共用一份, 设置变了等旧的都还了才重连, 盘点时全部让开."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

import pytest

from amane.cloud115.api import Cloud115LoginApp, Session
from amane.cloud115.connection import Connection, ConnectionHub, NotLoggedIn
from amane.cloud115.session_store import save_session
from amane.cloud115.transfer.courier import TransferSlots
from amane.cloud115.transfer.slots import Lane, Slots
from amane.config import HotSettings
from amane.config.manager import Cloud115Config

from .fake import FakeCloud115
from .jobs.links import FakeLinks
from .repack.bench import DiskCourier

if TYPE_CHECKING:
    from pathlib import Path

    from amane.cloud115.transfer.courier import Courier
    from amane.db.repository import Repository


class _Cloud(FakeCloud115):
    closed = False

    async def close(self) -> None:
        self.closed = True


class _Site:
    def __init__(self, data_dir: Path) -> None:
        self.hot = HotSettings()
        self.clouds: list[_Cloud] = []
        self.hub = ConnectionHub(lambda: self.hot, data_dir, repo=cast("Repository", None), connect=self._connect)

    def _connect(self, _session: Session, _cfg: Cloud115Config, _data_dir: Path, _line: str | None) -> Connection:
        def courier(_lane: Lane) -> Courier:
            raise AssertionError("这里不传文件")

        self.clouds.append(_Cloud())
        return Connection(self.clouds[-1], TransferSlots(5, 5), courier, FakeLinks(DiskCourier(self.clouds[-1])))

    def change(self, **cloud115: object) -> None:
        self.hot = self.hot.model_copy(update={"cloud115": self.hot.cloud115.model_copy(update=cloud115)})


@pytest.fixture
def site(tmp_path: Path) -> _Site:
    save_session(tmp_path, Session({"UID": "1"}, "1", None, Cloud115LoginApp.TV, datetime.now(UTC)))
    return _Site(tmp_path)


@pytest.mark.asyncio
async def test_one_connection_until_the_last_user_leaves(site: _Site) -> None:
    async with site.hub.lease() as first:
        async with site.hub.lease() as second:
            assert first.connection is second.connection
        assert not site.clouds[0].closed
    assert site.clouds[0].closed
    async with site.hub.lease() as third:
        assert third.connection is not first.connection
    assert [cloud.closed for cloud in site.clouds] == [True, True]


@pytest.mark.asyncio
async def test_changed_settings_reconnect_after_everyone_left(site: _Site) -> None:
    async def newcomer() -> Connection:
        async with site.hub.lease() as lease:
            return lease.connection

    async with site.hub.lease() as old:
        site.change(repack_uploads=3, repack_daily_gb=5)
        assert not old.outdated()  # 名额与上限途中就能改, 不用重连
        site.change(repack_download_direct=True)
        assert old.outdated()
        waiting = asyncio.create_task(newcomer())
        await asyncio.sleep(0.05)
        assert not waiting.done() and len(site.clouds) == 1
    async with asyncio.timeout(5):
        assert (await waiting) is not old.connection
    assert len(site.clouds) == 2


@pytest.mark.asyncio
async def test_not_logged_in_leaves_nothing_open(tmp_path: Path) -> None:
    site = _Site(tmp_path)
    with pytest.raises(NotLoggedIn, match="还没登录"):
        async with site.hub.lease():
            pass
    assert site.clouds == []


@pytest.mark.asyncio
async def test_quiet_stops_every_service_then_lets_them_go_on(site: _Site) -> None:
    calls: list[str] = []

    def service(name: str) -> None:
        async def halt() -> None:
            calls.append(f"halt {name}")
            assert site.hub.quieted

        site.hub.join(halt, lambda: calls.append(f"resume {name}"))

    service("a")
    service("b")
    with pytest.raises(RuntimeError):
        async with site.hub.quiet():
            calls.append("work")
            raise RuntimeError
    assert calls == ["halt a", "halt b", "work", "resume a", "resume b"]
    assert not site.hub.quieted


@pytest.mark.asyncio
async def test_lanes_take_turns_by_importance() -> None:
    """让路时只限后台重新打包; 等着的按 用户 → 弃置的包 → 后台 的顺序得到名额."""
    slots = Slots(2, background_limit=1)
    order: list[Lane] = []
    release = asyncio.Event()

    async def use(lane: Lane) -> None:
        async with slots.take(lane):
            order.append(lane)
            await release.wait()

    first = [asyncio.create_task(use(Lane.BACKGROUND)) for _ in range(2)]
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert order == [Lane.BACKGROUND]
    packs = asyncio.create_task(use(Lane.PACKS))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert order == [Lane.BACKGROUND, Lane.PACKS]
    later = [asyncio.create_task(use(lane)) for lane in (Lane.PACKS, Lane.USER)]
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(*first, packs, *later)
    assert order[2:] == [Lane.USER, Lane.PACKS, Lane.BACKGROUND]
