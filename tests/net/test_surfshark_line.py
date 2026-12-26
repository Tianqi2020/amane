"""(fork) Surfshark 节点的连接: 按需连接、没有请求就断开、失败后重试、挑选与停用节点、服务器列表的缓存."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio

from amane.net import surfshark_line
from amane.net.mihomo_line import LineError
from amane.net.nodes_in_use import nodes_in_use
from amane.net.surfshark import NodeCatalog, ServerListError
from amane.net.surfshark_line import (
    BARRED_S,
    DRAIN_S,
    EMPTY_SWAP_S,
    FAULT_DAYS,
    LOST_AFTER,
    PROVEN_BARRED_S,
    RETRY_S,
    SWAP_S,
    TRIAL_PASSES,
    InUse,
    LineSettings,
    NodeLine,
    NodeMemory,
    read_memory,
    write_memory,
)
from tests.helpers import LOAD_TOLERANT_TIMEOUT
from tests.net.surfshark_fakes import CODES, PRIVATE_KEY, Clock, FakeMihomo, server_list

pytestmark = pytest.mark.asyncio

SITE = "av_league"
type Make = Callable[..., NodeLine]


@pytest.fixture
def settings() -> LineSettings:
    return LineSettings(private_key=PRIVATE_KEY, address="10.0.0.2", count=2, idle_s=60)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest_asyncio.fixture
async def make(tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[Make]:
    monkeypatch.setattr(surfshark_line, "CHECK_S", 0.001)
    lines: list[NodeLine] = []

    async def listed() -> bytes:
        return server_list()

    async def installed() -> Path:
        return Path("mihomo")

    def build(
        mihomo: FakeMihomo,
        *,
        problems: list[str | None] | None = None,
        download: Callable[[], Awaitable[bytes]] = listed,
        program: Callable[[], Awaitable[Path]] = installed,
        in_use: InUse = nodes_in_use,
    ) -> NodeLine:
        line = NodeLine(
            tmp_path / "home",
            NodeCatalog(tmp_path / "servers.json", download),
            program,
            on_problem=(problems if problems is not None else []).append,
            clock=clock,
            open_exits=mihomo,
            address=mihomo.address,
            in_use=in_use,
        )
        lines.append(line)
        return line

    yield build
    for line in lines:
        await line.aclose()


async def _settled(line: NodeLine) -> list[str]:
    """请求一次, 等到连接成功或失败, 返回可用的节点."""
    line.exits(SITE)
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while line.status().state == "connecting":
            await asyncio.sleep(0.001)
    return _codes(line)


def _codes(line: NodeLine, site: str = SITE) -> list[str]:
    return [spec.node or "" for spec in line.exits(site)]


async def _until(line: NodeLine, state: str) -> None:
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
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
    assert mihomo.opened == [["aa-one", "bb-two"]]
    assert mihomo.programs == [Path("mihomo")] and mihomo.keys == {(PRIVATE_KEY, "10.0.0.2")}
    assert [n.state for n in line.status().nodes] == ["ready", "ready"]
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
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while mihomo.running:
            await asyncio.sleep(0.001)
    assert line.status().state == "off" and mihomo.running == 0


@pytest.mark.parametrize(
    ("mihomo", "ready"),
    [
        pytest.param(FakeMihomo(dead=["aa-one"]), ["bb-two", "cc-tri"], id="不通的不用"),
        pytest.param(FakeMihomo(addresses={"aa-one": "same", "bb-two": "same"}), ["aa-one", "cc-tri"], id="同一个IP"),
        pytest.param(FakeMihomo(dead=["aa-one", "bb-two"]), ["cc-tri"], id="只剩一个也用"),
        pytest.param(FakeMihomo(addresses={"aa-one": ""}), ["bb-two", "cc-tri"], id="没有返回IP"),
    ],
)
async def test_only_working_nodes_with_distinct_addresses(
    make: Make, settings: LineSettings, mihomo: FakeMihomo, ready: list[str]
) -> None:
    line = make(mihomo)
    line.configure(replace(settings, count=3))
    assert await _settled(line) == ready


async def test_failure_is_reported_and_retried_later(make: Make, settings: LineSettings, clock: Clock) -> None:
    mihomo = FakeMihomo(dead=CODES)
    problems: list[str | None] = []
    line = make(mihomo, problems=problems)
    line.configure(settings)
    assert await _settled(line) == []
    status = line.status()
    assert status.state == "failed" and status.problem == "2 个节点都连接不上" and status.retry_in_s == RETRY_S
    assert _codes(line) == [] and len(mihomo.opened) == 1  # 等待期内有请求也不重连
    clock.now += RETRY_S + 1
    mihomo.dead.clear()
    assert await _settled(line) == ["cc-tri", "dd-for"]  # 刚才不通的先不再挑选
    assert problems == ["2 个节点都连接不上", None]


@pytest.mark.parametrize("proven", [True, False], ids=["以前能用", "没有用过"])
async def test_node_that_worked_before_is_tried_again_soon(
    make: Make, settings: LineSettings, clock: Clock, proven: bool
) -> None:
    """重启时一时没有接通的节点, 以前能用的 ``RETRY_S`` 后再试, 不停用 ``DEAD_S``."""
    first = make(FakeMihomo())
    first.configure(replace(settings, skip=frozenset(CODES[2:])))
    assert await _settled(first) == ["aa-one", "bb-two"]
    for _ in range(TRIAL_PASSES if proven else 0):
        first.answered(SITE, "aa-one")
    await first.aclose()
    mihomo = FakeMihomo(dead=["aa-one"])
    line = make(mihomo)
    line.configure(replace(settings, skip=frozenset(CODES[2:])))
    assert await _settled(line) == ["bb-two"]
    mihomo.dead.clear()
    clock.now += RETRY_S + 1
    line.exits(SITE)
    if proven:
        await _wait(line, mihomo, 2)  # 换节点在后台做
    else:
        await asyncio.sleep(0.05)
    assert await _settled(line) == (["bb-two", "aa-one"] if proven else ["bb-two"])


async def test_line_reconnects_as_soon_as_the_first_node_is_free(
    make: Make, settings: LineSettings, clock: Clock
) -> None:
    """断开之后全部节点都在休息: 最早休息完的一到时间就连接, 不等满 ``RETRY_S``."""
    line = make(FakeMihomo())
    line.configure(replace(settings, skip=frozenset(CODES[2:])))
    assert await _settled(line) == ["aa-one", "bb-two"]
    clock.now += settings.idle_s + 1
    await _until(line, "idle")
    line.rest(SITE, "aa-one", 90)
    line.rest(SITE, "bb-two", 2700)
    assert await _settled(line) == []
    assert line.status().problem == "没有可用的节点: 列表里的节点都被排除了" and line.free_in(SITE) == 90
    clock.now += 91
    assert await _settled(line) == ["aa-one"]


async def test_program_that_cannot_be_installed_is_reported(make: Make, settings: LineSettings) -> None:
    async def missing() -> Path:
        raise LineError("下载 mihomo 失败: HTTP 503")

    mihomo = FakeMihomo()
    line = make(mihomo, program=missing)
    line.configure(settings)
    await _settled(line)
    assert line.status().problem == "下载 mihomo 失败: HTTP 503" and mihomo.opened == []


async def test_program_that_quits_is_reported(make: Make, settings: LineSettings) -> None:
    mihomo = FakeMihomo()
    line = make(mihomo)
    line.configure(settings)
    await _settled(line)
    mihomo.alive = False
    await _until(line, "failed")
    assert line.status().problem == "mihomo 意外退出" and line.exits(SITE) == ()


async def test_silent_node_is_dropped_until_the_line_reconnects(
    make: Make, settings: LineSettings, clock: Clock
) -> None:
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
    assert _codes(line) == ["bb-two"]
    assert [n.state for n in line.status().nodes] == ["lost", "ready"]
    for _ in range(LOST_AFTER):
        line.silent("bb-two")
    await _until(line, "failed")
    assert line.status().problem == "节点全部断线"
    line.silent("aa-one")  # 断开之后才失败的请求: 不报错
    clock.now += RETRY_S + 1
    assert await _settled(line) == ["cc-tri", "dd-for"]


async def test_barred_node_is_only_barred_on_that_site(make: Make, settings: LineSettings, clock: Clock) -> None:
    line = make(FakeMihomo())
    line.configure(settings)
    await _settled(line)
    for _ in range(TRIAL_PASSES - 1):
        line.answered(SITE, "aa-one")
    assert not line.proven(SITE, "aa-one")  # 还没有试用通过
    line.bar(SITE, "aa-one", "challenge")
    for _ in range(TRIAL_PASSES):
        line.answered(SITE, "bb-two")
    assert line.proven(SITE, "bb-two")
    line.bar(SITE, "bb-two", "http_403")
    assert not line.proven(SITE, "bb-two")  # 恢复后要重新试用
    assert _codes(line) == []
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


@pytest.mark.parametrize("worked", [False, True], ids=["试用期内被拦", "用过一阵才被拦"])
async def test_node_that_worked_is_tried_again_sooner(
    make: Make, settings: LineSettings, clock: Clock, worked: bool
) -> None:
    """用过一阵才被拦的停两小时再试一次; 又被拦就和试用期内一样停一天."""
    line = make(FakeMihomo())
    line.configure(replace(settings, idle_s=2 * BARRED_S, skip=frozenset(CODES[2:])))
    await _settled(line)
    for _ in range(TRIAL_PASSES if worked else 0):
        line.answered(SITE, "aa-one")
    line.bar(SITE, "aa-one", "challenge")
    clock.now += PROVEN_BARRED_S - 1
    assert _codes(line) == ["bb-two"]
    clock.now += 2
    assert _codes(line) == (["aa-one", "bb-two"] if worked else ["bb-two"])
    line.bar(SITE, "aa-one", "challenge")
    clock.now += BARRED_S - 1
    assert _codes(line) == ["bb-two"]
    clock.now += 2
    assert _codes(line) == ["aa-one", "bb-two"]


async def _wait(line: NodeLine, mihomo: FakeMihomo, opened: int) -> None:
    """等到第 ``opened`` 次连接完成."""
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while len(mihomo.opened) < opened or line.status().state != "running":
            await asyncio.sleep(0.001)


async def test_unusable_nodes_are_swapped_and_working_ones_stay(
    make: Make, settings: LineSettings, clock: Clock
) -> None:
    settings = replace(settings, count=3, idle_s=10 * SWAP_S)
    mihomo = FakeMihomo(dead=["bb-two"])
    line = make(mihomo)
    line.configure(settings)
    assert await _settled(line) == ["aa-one", "cc-tri"]
    line.bar(SITE, "aa-one", "http_429")
    clock.now += SWAP_S - 1
    await asyncio.sleep(0.01)
    assert len(mihomo.opened) == 1 and _codes(line) == ["cc-tri"]  # 攒一会再换
    clock.now += 2
    await _wait(line, mihomo, 2)
    assert _codes(line) == ["cc-tri", "dd-for", "ee-fiv"] and mihomo.running == 1
    clock.now += SWAP_S + 1
    await asyncio.sleep(0.01)
    assert len(mihomo.opened) == 2  # 够用了, 不再重连


async def test_limited_nodes_are_replaced_and_come_back_after_better_ones(
    make: Make, settings: LineSettings, clock: Clock
) -> None:
    """被限速的节点换掉, 到时间后可以再选, 但排在不好用次数更少的后面; 试用通过的记录保留."""
    codes = CODES[:4]

    async def download() -> bytes:
        return server_list(codes)

    mihomo = FakeMihomo()
    line = make(mihomo, download=download)
    line.configure(replace(settings, idle_s=10 * SWAP_S))
    assert await _settled(line) == ["aa-one", "bb-two"]
    for _ in range(TRIAL_PASSES):
        line.answered(SITE, "aa-one")
    line.rest(SITE, "aa-one", SWAP_S + 100)
    line.rest(SITE, "aa-one", 60)  # 同时发出的另一个请求也被限速: 只算一次
    assert _codes(line) == ["bb-two"] and not line.changing  # 还有节点可用, 不急着换
    clock.now += SWAP_S + 1
    await _wait(line, mihomo, 2)
    assert mihomo.opened[1] == ["bb-two", "cc-tri"]
    line.bar(SITE, "cc-tri", "http_403")
    clock.now += SWAP_S + 1
    await _wait(line, mihomo, 3)
    assert mihomo.opened[2] == ["bb-two", "dd-for"]  # aa-one 已经可以再用, 但 dd-for 没有不好用过
    line.bar(SITE, "dd-for", "http_403")
    clock.now += SWAP_S + 1
    await _wait(line, mihomo, 4)
    assert mihomo.opened[3] == ["bb-two", "aa-one"] and line.proven(SITE, "aa-one")


@pytest.mark.parametrize("others", [True, False], ids=["有节点可换", "没有节点可换"])
async def test_requests_wait_for_new_nodes_when_none_is_left(
    make: Make, settings: LineSettings, clock: Clock, others: bool
) -> None:
    """一个能用的都没有时提前换, 期间请求等新节点; 没有节点可换时不让请求等."""
    mihomo = FakeMihomo()
    line = make(mihomo)
    skip = frozenset() if others else frozenset(CODES[2:])
    line.configure(replace(settings, idle_s=10 * SWAP_S, skip=skip))
    await _settled(line)
    for code, seconds in (("aa-one", 900), ("bb-two", 300)):
        assert not line.changing
        line.rest(SITE, code, seconds)
    assert line.changing and line.exits(SITE) == () and line.free_in(SITE) == 300
    clock.now += EMPTY_SWAP_S + 1
    await asyncio.wait_for(line.settled(), 5)
    assert _codes(line) == (["cc-tri", "dd-for"] if others else [])
    assert len(mihomo.opened) == (2 if others else 1)
    clock.now += 300 - EMPTY_SWAP_S
    assert _codes(line) == (["cc-tri", "dd-for"] if others else ["bb-two"])


@pytest.mark.parametrize("reason", ["只在别的网站被拦", "没有别的节点"])
async def test_nodes_are_not_swapped_in_vain(make: Make, settings: LineSettings, clock: Clock, reason: str) -> None:
    settings = replace(settings, idle_s=10 * SWAP_S)
    mihomo = FakeMihomo()
    line = make(mihomo)
    if reason == "没有别的节点":
        settings = replace(settings, skip=frozenset(CODES[2:]))
    line.configure(settings)
    await _settled(line)
    line.bar("archive" if reason == "只在别的网站被拦" else SITE, "aa-one", "challenge")
    clock.now += SWAP_S + 1
    await asyncio.sleep(0.02)
    assert len(mihomo.opened) == 1 and line.status().state == "running"


@pytest.mark.parametrize(
    ("max_barred", "batches"),
    [
        pytest.param(0, [4, 4, 4, 4, 4, 2], id="不限制时换到都试过为止"),
        pytest.param(12, [4, 4, 4], id="达到上限后不再换"),
    ],
)
async def test_blocked_nodes_are_replaced(
    make: Make, settings: LineSettings, clock: Clock, max_barred: int, batches: list[int]
) -> None:
    codes = [f"n{i:02}-city" for i in range(22)]

    async def download() -> bytes:
        return server_list(codes)

    mihomo = FakeMihomo()
    line = make(mihomo, download=download)
    line.configure(replace(settings, count=4, max_barred=max_barred, idle_s=10 * SWAP_S))
    await _settled(line)
    for opened in range(1, len(batches) + 1):
        await _wait(line, mihomo, opened)
        for code in _codes(line):
            line.bar(SITE, code, "challenge")
        clock.now += SWAP_S + 1
    await asyncio.sleep(0.05)
    assert [len(batch) for batch in mihomo.opened] == batches
    assert len({code for batch in mihomo.opened for code in batch}) == sum(batches)


async def test_swapping_waits_for_requests_in_progress(make: Make, settings: LineSettings, clock: Clock) -> None:
    """换节点时能用的节点也会断开: 先停止分配, 等正在进行的请求结束; 一直不结束的到时间也断开."""
    mihomo = FakeMihomo()
    line = make(mihomo)
    line.configure(replace(settings, idle_s=SWAP_S * 9))
    await _settled(line)
    assert not line.changing
    line.take("bb-two")
    line.bar(SITE, "aa-one", "challenge")
    clock.now += SWAP_S + 1
    line.exits(SITE)
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while line.exits(SITE):
            await asyncio.sleep(0.001)
    await asyncio.sleep(0.02)
    assert line.changing and len(mihomo.opened) == 1 and mihomo.running == 1
    waiting = asyncio.create_task(line.settled())
    line.give_back("bb-two")
    await asyncio.wait_for(waiting, 5)
    assert mihomo.opened[1] == ["bb-two", "cc-tri"] and _codes(line) == ["bb-two", "cc-tri"]
    line.take("cc-tri")
    line.bar(SITE, "bb-two", "challenge")
    clock.now += SWAP_S + 1
    line.exits(SITE)
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while line.exits(SITE):
            await asyncio.sleep(0.001)
    clock.now += DRAIN_S + 1
    await _wait(line, mihomo, 3)
    assert mihomo.opened[2] == ["cc-tri", "dd-for"]


@pytest.mark.parametrize("write_s", [0.0, 0.05])
async def test_node_record_survives_a_restart(
    make: Make, settings: LineSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write_s: float
) -> None:
    """保存到一半时断开, 也要等写完才算断开: 否则旧内容会在断开之后才落盘."""

    def write(path: Path, memory: NodeMemory) -> None:
        time.sleep(write_s)
        write_memory(path, memory)

    monkeypatch.setattr(surfshark_line, "write_memory", write)
    first = make(FakeMihomo())
    first.configure(replace(settings, prefer=("aa-one", "ff-six")))
    assert await _settled(first) == ["aa-one", "ff-six"]
    first.bar(SITE, "aa-one", "challenge")
    await first.aclose()
    mihomo = FakeMihomo()
    second = make(mihomo)
    second.configure(settings)
    assert await _settled(second) == ["ff-six", "bb-two"]  # 沿用能用的, 不再试用被拦的
    await second.aclose()
    record = tmp_path / "nodes.json"
    assert read_memory(record).last_used == ["ff-six", "bb-two"]
    record.write_text("{", encoding="utf-8")
    third = make(FakeMihomo())
    third.configure(settings)
    assert await _settled(third) == ["aa-one", "bb-two"]  # 记录损坏时重新挑选


async def test_proven_nodes_need_no_new_trial_after_a_restart(make: Make, settings: LineSettings) -> None:
    """重启之后, 试用通过的节点再被拦只停 ``PROVEN_BARRED_S``; 没有试用完的和通过之后又被拦的仍要试用."""
    first = make(FakeMihomo())
    first.configure(replace(settings, count=3))
    aa, bb, cc = await _settled(first)
    for code, passes in ((aa, TRIAL_PASSES), (bb, TRIAL_PASSES - 1), (cc, TRIAL_PASSES)):
        for _ in range(passes):
            first.answered(SITE, code)
    first.bar(SITE, cc, "challenge")
    await first.aclose()
    second = make(FakeMihomo())
    second.configure(replace(settings, count=3))
    await _settled(second)
    assert [second.proven(SITE, code) for code in (aa, bb, cc)] == [True, False, False]
    assert not second.proven("wayback", aa)  # 各网站分别试用


async def test_only_recent_faults_count_after_a_restart(make: Make, settings: LineSettings, tmp_path: Path) -> None:
    """不好用的次数重启后仍然有效, 超过 ``FAULT_DAYS`` 天的不再计算."""
    record = tmp_path / "nodes.json"
    now = datetime.now(UTC)
    long_ago = now - timedelta(days=FAULT_DAYS, minutes=1)
    write_memory(record, NodeMemory(faults={"aa-one": [long_ago] * 3, "bb-two": [now] * 2, "cc-tri": [now]}))
    line = make(FakeMihomo(dead=["dd-for"]))
    line.configure(replace(settings, skip=frozenset(CODES[4:]), count=3))
    assert await _settled(line) == ["aa-one", "cc-tri"]
    await line.aclose()
    faults = read_memory(record).faults
    assert {code: len(times) for code, times in faults.items()} == {"bb-two": 2, "cc-tri": 1, "dd-for": 1}


async def test_barred_nodes_in_an_old_record_count_once(make: Make, settings: LineSettings, tmp_path: Path) -> None:
    """旧版保存的文件没有次数: 被拦过的节点恢复之后也排在没有出过问题的后面."""
    until = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    barred = [{"site": SITE, "code": "aa-one", "until": until}]
    (tmp_path / "nodes.json").write_text(json.dumps({"last_used": ["cc-tri"], "barred": barred}), encoding="utf-8")
    line = make(FakeMihomo())
    line.configure(replace(settings, skip=frozenset(CODES[3:]), count=2))
    assert await _settled(line) == ["cc-tri", "bb-two"]


async def test_nodes_used_by_other_programs_are_left_to_them(make: Make, settings: LineSettings) -> None:
    """别的软件正在使用的节点不连接, 旧连接还在使用的也不连接; 使用中的节点被别的软件选中时立刻换掉, 不等到换节点的时间."""
    url = "http://127.0.0.1:1/proxies/x"
    selected, connected = {"aa-one"}, {"bb-two"}

    async def in_use(urls: Sequence[str], *, lingering: bool = False) -> frozenset[str]:
        assert tuple(urls) == (url,)
        return frozenset(selected | connected if lingering else selected)

    mihomo = FakeMihomo()
    line = make(mihomo, in_use=in_use)
    line.configure(replace(settings, in_use_urls=(url,)))
    assert await _settled(line) == ["cc-tri", "dd-for"]
    selected.add("ee-fiv")  # 与使用中的节点无关: 不打断
    await asyncio.sleep(0.02)
    assert len(mihomo.opened) == 1
    selected.add("cc-tri")
    await _wait(line, mihomo, 2)
    assert mihomo.opened[1] == ["dd-for", "ff-six"] and mihomo.running == 1


async def test_without_a_list_the_line_reports_why(make: Make, settings: LineSettings) -> None:
    async def download() -> bytes:
        raise ServerListError("取不到 Surfshark 服务器列表: HTTP 503")

    line = make(FakeMihomo(), download=download)
    line.configure(settings)
    await _settled(line)
    assert line.status().problem == line.status().list_problem == "取不到 Surfshark 服务器列表: HTTP 503"
