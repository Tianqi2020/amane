"""(fork) Surfshark 节点的连接: 按需连接、没有请求就断开、失败后重试、挑选与停用节点、服务器列表的缓存."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import replace
from pathlib import Path

import pytest
import pytest_asyncio

from amane.net import surfshark_line
from amane.net.surfshark import ServerListError
from amane.net.surfshark_line import BARRED_S, LOST_AFTER, RETRY_S, TRIAL_PASSES, LineSettings, NodeLine
from tests.net.surfshark_fakes import CODES, KEY_FILE, Clock, FakeMihomo, server_list

pytestmark = pytest.mark.asyncio

SITE = "av_league"
type Make = Callable[..., NodeLine]


@pytest.fixture
def settings(tmp_path: Path) -> LineSettings:
    key = tmp_path / "key.conf"
    key.write_text(KEY_FILE, encoding="utf-8")
    return LineSettings(program=tmp_path / "mihomo", key_file=key, count=2, idle_s=60)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest_asyncio.fixture
async def make(tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[Make]:
    monkeypatch.setattr(surfshark_line, "CHECK_S", 0.001)
    lines: list[NodeLine] = []

    async def listed() -> bytes:
        return server_list()

    def build(
        mihomo: FakeMihomo,
        *,
        problems: list[str | None] | None = None,
        download: Callable[[], Awaitable[bytes]] = listed,
    ) -> NodeLine:
        line = NodeLine(
            tmp_path / "home",
            on_problem=(problems if problems is not None else []).append,
            clock=clock,
            open_exits=mihomo,
            download=download,
            address=mihomo.address,
        )
        lines.append(line)
        return line

    yield build
    for line in lines:
        await line.aclose()


async def _settled(line: NodeLine) -> list[str]:
    """请求一次, 等到连接成功或失败, 返回可用的节点."""
    line.exits(SITE)
    async with asyncio.timeout(5):
        while line.status().state == "connecting":
            await asyncio.sleep(0.001)
    return _codes(line)


def _codes(line: NodeLine, site: str = SITE) -> list[str]:
    return [spec.node or "" for spec in line.exits(site)]


async def _until(line: NodeLine, state: str) -> None:
    async with asyncio.timeout(5):
        while line.status().state != state:
            await asyncio.sleep(0.001)


async def test_connects_on_first_use_and_disconnects_when_idle(
    make: Make, settings: LineSettings, clock: Clock
) -> None:
    mihomo = FakeMihomo()
    line = make(mihomo)
    assert line.exits(SITE) == () and line.status().state == "off"
    line.configure(settings)
    assert line.status().state == "idle" and mihomo.opened == []
    assert line.exits(SITE) == ()  # 第一次请求只触发连接, 不等待
    assert await _settled(line) == ["aa-one", "bb-two"]
    assert mihomo.opened == [["aa-one", "bb-two", "cc-tri", "dd-for"]]  # 多连接两个备用
    assert mihomo.programs == [settings.program] and mihomo.keys == ["FAKE-KEY="]
    assert [n.state for n in line.status().nodes] == ["ready", "ready", "spare", "spare"]
    clock.now += settings.idle_s + 1
    await _until(line, "idle")
    assert mihomo.running == 0
    assert await _settled(line) == ["aa-one", "bb-two"]  # 有请求时重新连接, 沿用上次的节点


async def test_same_settings_keep_the_connection_and_changes_reconnect(make: Make, settings: LineSettings) -> None:
    mihomo = FakeMihomo()
    line = make(mihomo)
    line.configure(settings)
    await _settled(line)
    line.configure(replace(settings))
    await asyncio.sleep(0.01)
    assert len(mihomo.opened) == 1 and mihomo.running == 1
    line.configure(replace(settings, count=1, skip=frozenset({"aa-one"}), prefer=("ff-six",)))
    await _until(line, "idle")
    assert mihomo.running == 0
    assert await _settled(line) == ["ff-six"]
    assert "aa-one" not in mihomo.opened[1]
    line.configure(None)
    await asyncio.sleep(0.01)
    assert line.status().state == "off" and mihomo.running == 0


@pytest.mark.parametrize(
    ("mihomo", "ready"),
    [
        pytest.param(FakeMihomo(dead=["aa-one"]), ["bb-two", "cc-tri"], id="不通的换成备用"),
        pytest.param(FakeMihomo(addresses={"aa-one": "same", "bb-two": "same"}), ["aa-one", "cc-tri"], id="同一个IP"),
        pytest.param(FakeMihomo(dead=["aa-one", "bb-two", "cc-tri"]), ["dd-for"], id="只剩一个也用"),
        pytest.param(FakeMihomo(addresses={"aa-one": ""}), ["bb-two", "cc-tri"], id="没有返回IP"),
    ],
)
async def test_only_working_nodes_with_distinct_addresses(
    make: Make, settings: LineSettings, mihomo: FakeMihomo, ready: list[str]
) -> None:
    line = make(mihomo)
    line.configure(settings)
    assert await _settled(line) == ready


async def test_failure_is_reported_and_retried_later(make: Make, settings: LineSettings, clock: Clock) -> None:
    mihomo = FakeMihomo(dead=CODES)
    problems: list[str | None] = []
    line = make(mihomo, problems=problems)
    line.configure(settings)
    assert await _settled(line) == []
    status = line.status()
    assert status.state == "failed" and status.problem == "4 个节点都连接不上" and status.retry_in_s == RETRY_S
    assert _codes(line) == [] and len(mihomo.opened) == 1  # 等待期内有请求也不重连
    clock.now += RETRY_S + 1
    mihomo.dead.clear()
    assert await _settled(line) == ["ee-fiv", "ff-six"]  # 刚才不通的先不再挑选
    assert problems == ["4 个节点都连接不上", None]


@pytest.mark.parametrize(
    ("break_it", "expected"),
    [
        pytest.param(lambda s: s.key_file.unlink(), "读不出 WireGuard 配置文件: FileNotFoundError", id="没有密钥文件"),
        pytest.param(lambda s: s.key_file.write_text("hello"), "不是 WireGuard 的配置文件", id="密钥文件不对"),
    ],
)
async def test_unusable_key_file(
    make: Make, settings: LineSettings, break_it: Callable[[LineSettings], object], expected: str
) -> None:
    break_it(settings)
    line = make(FakeMihomo())
    line.configure(settings)
    await _settled(line)
    assert expected in (line.status().problem or "")


async def test_program_that_quits_is_reported(make: Make, settings: LineSettings) -> None:
    mihomo = FakeMihomo()
    line = make(mihomo)
    line.configure(settings)
    await _settled(line)
    mihomo.alive = False
    await _until(line, "failed")
    assert line.status().problem == "mihomo 意外退出" and line.exits(SITE) == ()


async def test_silent_node_is_replaced_by_a_spare(make: Make, settings: LineSettings) -> None:
    line = make(FakeMihomo())
    line.configure(settings)
    await _settled(line)
    for _ in range(LOST_AFTER - 1):
        line.silent("aa-one")
    line.answered(SITE, "aa-one")  # 中间成功过一次: 重新计数
    line.silent("aa-one")
    assert _codes(line) == ["aa-one", "bb-two"]
    for _ in range(LOST_AFTER - 1):
        line.silent("aa-one")
    assert _codes(line) == ["bb-two", "cc-tri"]
    assert [n.state for n in line.status().nodes] == ["lost", "ready", "ready", "spare"]
    for code in ("bb-two", "cc-tri", "dd-for"):
        for _ in range(LOST_AFTER):
            line.silent(code)
    await _until(line, "failed")
    assert line.status().problem == "节点全部断线"
    line.silent("aa-one")  # 断开之后才失败的请求: 不报错


async def test_barred_node_is_only_barred_on_that_site(make: Make, settings: LineSettings, clock: Clock) -> None:
    line = make(FakeMihomo())
    line.configure(settings)
    await _settled(line)
    for _ in range(TRIAL_PASSES - 1):
        line.answered(SITE, "aa-one")
    assert line.bar(SITE, "aa-one", "challenge") is False  # 还没有试用通过
    for _ in range(TRIAL_PASSES):
        line.answered(SITE, "bb-two")
    assert line.bar(SITE, "bb-two", "http_403") is True
    assert _codes(line) == ["cc-tri", "dd-for"]
    assert _codes(line, "archive") == ["aa-one", "bb-two"]
    assert line.status().nodes[0].barred_sites == [SITE]
    line.configure(replace(settings, idle_s=2 * BARRED_S))  # 断开重连后仍然有效
    await _until(line, "idle")
    assert await _settled(line) == ["cc-tri", "dd-for"]
    clock.now += BARRED_S + 1
    assert _codes(line) == ["cc-tri", "dd-for"] and line.status().state == "running"
    line.configure(replace(settings, prefer=("aa-one",)))
    await _until(line, "idle")
    assert await _settled(line) == ["aa-one", "cc-tri"]  # 过了一天可以再用


class TestServerList:
    async def test_cache_is_used_for_a_day_then_refreshed(self, make: Make, tmp_path: Path) -> None:
        replies = [server_list(["aa-one"]), server_list(["bb-two"])]

        async def download() -> bytes:
            return replies.pop(0)

        line = make(FakeMihomo(), download=download)
        for _ in range(2):
            assert [n.code for n in (await line.server_list()).nodes] == ["aa-one"]
        _age(tmp_path)
        assert [n.code for n in (await line.server_list()).nodes] == ["bb-two"]

    @pytest.mark.parametrize("reply", [b"<html>", b"[]", ServerListError("取不到")], ids=["格式变了", "空", "取不到"])
    async def test_old_list_is_kept_when_refresh_fails(
        self, make: Make, tmp_path: Path, reply: bytes | ServerListError
    ) -> None:
        replies: list[bytes | ServerListError] = [server_list(["aa-one"]), reply]

        async def download() -> bytes:
            item = replies.pop(0)
            if isinstance(item, ServerListError):
                raise item
            return item

        line = make(FakeMihomo(), download=download)
        await line.server_list()
        _age(tmp_path)
        assert [n.code for n in (await line.server_list()).nodes] == ["aa-one"]
        assert line.status().list_problem

    async def test_without_a_list_the_line_reports_why(self, make: Make, settings: LineSettings) -> None:
        async def download() -> bytes:
            raise ServerListError("取不到 Surfshark 服务器列表: HTTP 503")

        line = make(FakeMihomo(), download=download)
        line.configure(settings)
        await _settled(line)
        assert line.status().problem == "取不到 Surfshark 服务器列表: HTTP 503"


def _age(tmp_path: Path) -> None:
    path = tmp_path / "home" / "servers.json"
    old = path.stat().st_mtime - 2 * 86400
    os.utime(path, (old, old))
