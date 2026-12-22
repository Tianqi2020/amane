"""专用线路: 读 WireGuard 配置文件, 起停 mihomo, 确认真的通了才用."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.llm.service_process import pid_alive
from amane.net.mihomo_line import LineError, drop_leftover, mihomo_line, parse_wireguard

from .fake_mihomo import BROKEN, DEAF, GOOD, PRIVATE_KEY, conf

if TYPE_CHECKING:
    from .fake_mihomo import Mihomo

SITE = "https://site.example/"


def _started(home: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in (home / "started.jsonl").read_text().splitlines()]


def _servers(home: Path) -> list[str]:
    return [entry["config"]["proxies"][0]["server"] for entry in _started(home)]  # type: ignore[index]


@pytest.mark.parametrize(
    ("text", "says"),
    [
        pytest.param("", "不是 WireGuard", id="空文件"),
        pytest.param("server: 1\nport: 2", "不是 WireGuard", id="别的格式"),
        pytest.param("[Interface]\nPrivateKey = x", "不是 WireGuard", id="没有节点一段"),
        pytest.param(conf(drop=["PrivateKey"]), "缺少 Interface 的 PrivateKey", id="没有私钥"),
        pytest.param(conf(PublicKey=" "), "缺少 Peer 的 PublicKey", id="公钥是空的"),
        pytest.param(conf(Endpoint="node.example.com"), "Endpoint 应为", id="没有端口"),
        pytest.param(conf(Endpoint="node.example.com:70000"), "Endpoint 应为", id="端口超出范围"),
        pytest.param(conf(Address="fd00::2/64"), "IPv4", id="只有 IPv6"),
        pytest.param(conf(MTU="9000"), "MTU", id="MTU 太大"),
    ],
)
def test_bad_config_file_is_explained_without_its_contents(text: str, says: str) -> None:
    with pytest.raises(LineError, match=says) as caught:
        parse_wireguard(text)
    assert PRIVATE_KEY not in str(caught.value)


def test_config_file_values() -> None:
    node = parse_wireguard(conf("node.example.com", MTU="1420"))
    assert (node.host, node.port, node.address, node.mtu) == ("node.example.com", 51820, "10.0.0.2", 1420)
    assert parse_wireguard(conf()).mtu == 1280
    assert PRIVATE_KEY not in repr(node)


@pytest.mark.asyncio
async def test_line_tries_each_address_until_one_really_connects(mihomo: Mihomo, tmp_path: Path) -> None:
    """端口开了不算通; 第一个地址不通就换下一个. 用完进程和记号都不留."""
    home = mihomo.install(tmp_path / "line")

    async def resolve(host: str) -> list[str]:
        assert host == "node.example.com"
        return [BROKEN, DEAF, GOOD]

    async def probe(_url: str, _site: str, _timeout: float) -> str | None:
        return None if _servers(home)[-1] == GOOD else "Timeout"

    node = mihomo.node(conf("node.example.com"))
    async with mihomo_line(mihomo.program, node, home, SITE, timeout=3, resolve=resolve, probe=probe) as line:
        assert line is not None and line.alive
        assert line.url == f"http://127.0.0.1:{line.port}"
        pid = int((home / "mihomo.pid").read_text())

    assert _servers(home) == [BROKEN, DEAF, GOOD]
    last = _started(home)[-1]
    assert PRIVATE_KEY not in json.dumps(last["argv"])
    config = last["config"]
    assert isinstance(config, dict)
    assert (config["bind-address"], config["allow-lan"], config["mixed-port"]) == ("127.0.0.1", False, line.port)
    assert not line.alive and not pid_alive(pid)
    assert not (home / "mihomo.pid").exists()


@pytest.mark.parametrize(
    ("server", "says"),
    [pytest.param(BROKEN, "一启动就退出了: fatal", id="起不来"), pytest.param(DEAF, "Timeout", id="连不通")],
)
@pytest.mark.asyncio
async def test_line_that_never_connects_says_why_without_secrets(
    mihomo: Mihomo, tmp_path: Path, server: str, says: str
) -> None:
    home = mihomo.install(tmp_path / "line")

    async def probe(_url: str, _site: str, _timeout: float) -> str | None:
        return "Timeout"

    with pytest.raises(LineError, match=says) as caught:
        async with mihomo_line(mihomo.program, mihomo.node(conf(server)), home, SITE, timeout=2, probe=probe):
            pytest.fail("不该用上")
    assert PRIVATE_KEY not in str(caught.value) and server not in str(caught.value)
    assert not (home / "mihomo.pid").exists()


@pytest.mark.parametrize(
    ("program", "node", "says"),
    [
        pytest.param("x", "", "要同时填", id="只填了程序"),
        pytest.param("", "x", "要同时填", id="只填了节点"),
        pytest.param("/nowhere/mihomo", "x", "找不到 mihomo", id="程序不在"),
        pytest.param(None, "/nowhere/node.conf", "读不出", id="节点文件不在"),
    ],
)
@pytest.mark.asyncio
async def test_line_settings_that_cannot_work(
    mihomo: Mihomo, tmp_path: Path, program: str | None, node: str, says: str
) -> None:
    with pytest.raises(LineError, match=says):
        async with mihomo_line(mihomo.program if program is None else program, node, tmp_path / "line", SITE):
            pytest.fail("不该用上")


@pytest.mark.asyncio
async def test_no_line_unless_set(tmp_path: Path) -> None:
    async with mihomo_line("", "", tmp_path / "line", SITE) as line:
        assert line is None
    assert not (tmp_path / "line").exists()


@pytest.mark.parametrize(
    "same_program", [pytest.param(True, id="是上次留下的"), pytest.param(False, id="给了别的程序")]
)
def test_leftover_process_is_stopped_only_if_it_is_ours(tmp_path: Path, same_program: bool) -> None:
    """上次被强行结束, 线路还开着; 或它的进程号后来给了别的程序."""
    other = tmp_path / "mihomo"
    other.touch()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        pid_file = tmp_path / "mihomo.pid"
        pid_file.write_text(str(child.pid))
        drop_leftover(pid_file, Path(sys.executable) if same_program else other)
        assert not pid_file.exists()
        if same_program:
            child.wait(timeout=10)
        else:
            assert child.poll() is None
    finally:
        child.kill()
        child.wait()
