"""专用线路: 起停 mihomo, 确认真的通了才用."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.llm.service_process import pid_alive
from amane.net.mihomo_line import LineError, drop_leftover, mihomo_line

from .fake_mihomo import BROKEN, COMPLAINING, DEAF, GOOD, PRIVATE_KEY, node

if TYPE_CHECKING:
    from .fake_mihomo import Mihomo

SITE = "https://site.example/"


def _started(home: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in (home / "started.jsonl").read_text().splitlines()]


def _servers(home: Path) -> list[str]:
    return [entry["config"]["proxies"][0]["server"] for entry in _started(home)]  # type: ignore[index]


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        pytest.param({"private_key": ""}, "私钥不对", id="没填私钥"),
        pytest.param({"private_key": "C" * 43}, "私钥不对", id="少复制一个字符"),
        pytest.param({"private_key": "密" * 44}, "私钥不对", id="不是密钥"),
        pytest.param({"public_key": "x"}, "公钥不对", id="节点公钥不对"),
        pytest.param({"address": "10.0.0.2/16"}, "隧道地址", id="地址带了掩码"),
        pytest.param({"address": "fd00::2"}, "隧道地址", id="只有 IPv6"),
    ],
)
def test_bad_key_or_address_is_explained_without_its_value(changes: dict[str, str], says: str) -> None:
    with pytest.raises(LineError, match=says) as caught:
        replace(node(), **changes)  # type: ignore[arg-type]
    assert all(not value or value not in str(caught.value) for value in changes.values())


def test_node_does_not_show_the_key() -> None:
    assert PRIVATE_KEY not in repr(node())


@pytest.mark.asyncio
async def test_line_tries_each_address_until_one_really_connects(mihomo: Mihomo, tmp_path: Path) -> None:
    """端口开了不算通; 第一个地址不通就换下一个. 用完进程和记号都不留."""
    home = mihomo.install(tmp_path / "line")

    async def resolve(host: str) -> list[str]:
        assert host == "node.example.com"
        return [BROKEN, DEAF, GOOD]

    async def probe(_url: str, _site: str, _timeout: float) -> str | None:
        return None if _servers(home)[-1] == GOOD else "Timeout"

    city = node("node.example.com")
    async with mihomo_line(mihomo.program, city, home, SITE, timeout=3, resolve=resolve, probe=probe) as line:
        assert line.alive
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
    [
        pytest.param(BROKEN, "一启动就退出了: fatal", id="起不来"),
        pytest.param(DEAF, "Timeout; 私钥不对、节点停用", id="连不通"),
        pytest.param(COMPLAINING, "Timeout; .*level=error .*handshake", id="连不通且说了原因"),
    ],
)
@pytest.mark.asyncio
async def test_line_that_never_connects_says_why_without_secrets(
    mihomo: Mihomo, tmp_path: Path, server: str, says: str
) -> None:
    home = mihomo.install(tmp_path / "line")

    async def probe(_url: str, _site: str, _timeout: float) -> str | None:
        return "Timeout"

    with pytest.raises(LineError, match=says) as caught:
        async with mihomo_line(mihomo.program, node(server), home, SITE, timeout=2, probe=probe):
            pytest.fail("不该用上")
    assert PRIVATE_KEY not in str(caught.value) and server not in str(caught.value)
    assert not (home / "mihomo.pid").exists()


@pytest.mark.asyncio
async def test_line_whose_program_cannot_run(tmp_path: Path) -> None:
    with pytest.raises(LineError, match="无法启动 mihomo"):
        async with mihomo_line(tmp_path / "mihomo", node(), tmp_path / "line", SITE):
            pytest.fail("不该用上")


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
