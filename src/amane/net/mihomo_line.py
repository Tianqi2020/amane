"""(fork) 专用线路: 起一个 mihomo, 把本机一个临时端口接到用户的 WireGuard 节点, 用完就停.

常见代理软件的 WireGuard 在程序内部重做一遍 TCP, 用的是 Reno: 往返时间长时, 偶尔丢包就把上传速度压得很低.
mihomo 可以换成 BBR, 同一个节点快几倍. 因此不接用户已有的代理端口, 也不改它的设置.

节点从用户给的 WireGuard 配置文件 (.conf) 读, 不写进设置、日志与命令行: 交给 mihomo 的配置走标准输入.
节点域名先问公共 DNS 换成地址: 装了代理软件的电脑, 系统 DNS 常把它解析成假地址. 端口开了不代表线路通了 (节点地址错时照样开),
所以每个地址都发一个真实请求试过才算就绪.
"""

from __future__ import annotations

import asyncio
import configparser
import ipaddress
import json
import os
import socket
import subprocess
import sys
import threading
from collections import deque
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException
from pydantic import BaseModel, ValidationError

from ..llm.service_process import process_exe, terminate_tree

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

logger = structlog.get_logger()

_READY_S = 10.0
"""一个地址试多久."""
_DNS_URL = "https://1.1.1.1/dns-query"
_DNS_A = 1
_CREATE_NO_WINDOW = 0x08000000
_DEFAULT_MTU = 1280
_PID_FILE = "mihomo.pid"
_NODE = "node"


class LineError(Exception):
    """线路起不来. 说明里没有密钥与节点地址."""


@dataclass(frozen=True, slots=True)
class WireGuardNode:
    address: str = field(repr=False)
    """本机在隧道里的 IPv4 地址, 不带掩码."""
    private_key: str = field(repr=False)
    public_key: str = field(repr=False)
    host: str = field(repr=False)
    port: int
    preshared_key: str | None = field(default=None, repr=False)
    mtu: int = _DEFAULT_MTU


def parse_wireguard(text: str) -> WireGuardNode:
    """读 WireGuard 的 ``.conf``. 缺了什么、哪一项不对都抛 ``LineError``, 不带原文."""
    parser = configparser.ConfigParser(interpolation=None, strict=False, delimiters=("=",))
    try:
        parser.read_string(text)
        interface, peer = parser["Interface"], parser["Peer"]
    except configparser.Error, KeyError:
        raise LineError("不是 WireGuard 的配置文件: 要有 [Interface] 和 [Peer] 两段") from None

    def need(section: configparser.SectionProxy, key: str) -> str:
        value = (section.get(key) or "").strip()
        if not value:
            raise LineError(f"WireGuard 配置文件里缺少 {section.name} 的 {key}")
        return value

    host, _, port = need(peer, "Endpoint").rpartition(":")
    mtu = (interface.get("MTU") or "").strip() or str(_DEFAULT_MTU)
    if not host or not port.isdecimal() or not 0 < int(port) < 65536:
        raise LineError("WireGuard 配置文件里的 Endpoint 应为「地址:端口」")
    if not mtu.isdecimal() or not 576 <= int(mtu) <= 1500:
        raise LineError("WireGuard 配置文件里的 MTU 应为 576 到 1500 的整数")
    return WireGuardNode(
        address=_ipv4(need(interface, "Address")),
        private_key=need(interface, "PrivateKey"),
        public_key=need(peer, "PublicKey"),
        host=host.strip("[]"),
        port=int(port),
        preshared_key=(peer.get("PresharedKey") or "").strip() or None,
        mtu=int(mtu),
    )


def _ipv4(value: str) -> str:
    for item in value.split(","):
        try:
            return str(ipaddress.IPv4Interface(item.strip()).ip)
        except ValueError:
            continue
    raise LineError("WireGuard 配置文件里的 Address 要有一个 IPv4 地址")


def mihomo_config(node: WireGuardNode, server: str, port: int) -> str:
    """给 mihomo 的配置 (JSON 也是合法的 YAML). ``server`` 是节点的地址, 已从域名换好."""
    proxy: dict[str, object] = {
        "name": _NODE,
        "type": "wireguard",
        "server": server,
        "port": node.port,
        "ip": node.address,
        "allowed-ips": ["0.0.0.0/0"],
        "private-key": node.private_key,
        "public-key": node.public_key,
        "mtu": node.mtu,
        "udp": True,
        "ip-stack": {"mode": "mips", "congestion-controller": "bbr3"},
    }
    if node.preshared_key is not None:
        proxy["pre-shared-key"] = node.preshared_key
    return json.dumps(
        {
            "mixed-port": port,
            "bind-address": "127.0.0.1",
            "allow-lan": False,
            "mode": "rule",
            "log-level": "error",
            "ipv6": False,
            "dns": {"enable": True, "nameserver": ["system"]},
            "proxies": [proxy],
            "rules": [f"MATCH,{_NODE}"],
        }
    )


class MihomoLine:
    """跑着的线路. ``url`` 是它的代理地址."""

    def __init__(self, process: subprocess.Popen[bytes], port: int, pid_file: Path, secrets: tuple[str, ...]) -> None:
        self._process = process
        self._pid_file = pid_file
        self._secrets = secrets
        self._output: deque[str] = deque(maxlen=20)
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        self.port = port
        self.url = f"http://127.0.0.1:{port}"

    @property
    def alive(self) -> bool:
        return self._process.poll() is None

    def _read(self) -> None:
        assert self._process.stdout is not None
        for raw in self._process.stdout:
            self._output.append(raw.decode("utf-8", errors="replace").strip())

    def said(self) -> str:
        """最后一行输出, 去掉密钥与节点地址."""
        text = next((line for line in reversed(self._output) if line), "没有输出")
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text[:300]

    def close(self) -> None:
        """(同步)"""
        self._process.kill()
        self._process.wait()
        self._reader.join(timeout=2)
        self._pid_file.unlink(missing_ok=True)


def _read_node(program: Path, node_file: Path) -> WireGuardNode:
    """(同步)"""
    if not program.is_file():
        raise LineError(f"找不到 mihomo 程序: {program}")
    try:
        return parse_wireguard(node_file.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError) as exc:
        raise LineError(f"读不出 WireGuard 配置文件: {type(exc).__name__}") from None


def free_port() -> int:
    """本机现在空着的一个端口."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def start_mihomo(program: Path, config: str, home: Path, port: int, secrets: tuple[str, ...]) -> MihomoLine:
    """(同步) 起进程, 不等它就绪. ``port`` 是 ``config`` 里监听的端口, ``secrets`` 是它的输出里要遮掉的内容."""
    home.mkdir(parents=True, exist_ok=True)
    pid_file = home / _PID_FILE
    drop_leftover(pid_file, program)
    env = {name: value for name, value in os.environ.items() if not name.upper().startswith("CLASH_")}
    try:
        process = subprocess.Popen(
            [str(program), "-d", str(home), "-f", "-"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=_CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except OSError as exc:
        raise LineError(f"无法启动 mihomo: {exc.strerror or type(exc).__name__}") from None
    pid_file.write_text(str(process.pid), encoding="ascii")
    line = MihomoLine(process, port, pid_file, tuple(filter(None, secrets)))
    assert process.stdin is not None
    with suppress(OSError), process.stdin as stdin:  # 已经退出时写不进去, 由等就绪的那边报原因
        stdin.write(config.encode())
    return line


def _start(program: Path, node: WireGuardNode, server: str, home: Path) -> MihomoLine:
    """(同步)"""
    port = free_port()
    secrets = (node.private_key, node.public_key, node.preshared_key or "", node.host, server, node.address)
    return start_mihomo(program, mihomo_config(node, server, port), home, port, secrets)


def drop_leftover(pid_file: Path, program: Path) -> None:
    """上次程序被强行结束时留下的 mihomo. 进程号可能已经给了别的程序, 核对过可执行文件才结束."""
    try:
        pid = int(pid_file.read_text(encoding="ascii"))
    except OSError, ValueError:
        return
    exe = process_exe(pid)
    if exe is not None and os.path.normcase(os.path.realpath(exe)) == os.path.normcase(os.path.realpath(program)):
        terminate_tree(pid, force=True)
        logger.info("leftover mihomo line stopped", pid=pid)
    pid_file.unlink(missing_ok=True)


class _DnsAnswer(BaseModel):
    type: int
    data: str


class _DnsReply(BaseModel):
    Answer: list[_DnsAnswer] = []


async def node_addresses(host: str) -> list[str]:
    """节点域名的 IPv4 地址; 本来就是地址的原样返回."""
    try:
        return [str(ipaddress.IPv4Address(host))]
    except ValueError:
        pass
    try:
        async with AsyncSession() as http:
            reply = await http.get(
                _DNS_URL, params={"name": host, "type": "A"}, headers={"accept": "application/dns-json"}, timeout=10
            )
        found = _DnsReply.model_validate_json(reply.content)
    except (RequestException, ValidationError) as exc:
        raise LineError(f"查不到节点的地址, 公共 DNS 没有正常回答: {type(exc).__name__}") from None
    addresses = sorted(item.data for item in found.Answer if item.type == _DNS_A)
    if not addresses:
        raise LineError("查不到节点的地址: 域名不存在或没有 IPv4 地址")
    return addresses


async def fetch_through(url: str, probe_url: str, timeout: float) -> str | None:
    """经线路 ``url`` 访问 ``probe_url``; 有回答就算通, 不看状态码. 返回哪里不对, 通了为空."""
    try:
        async with AsyncSession(proxy=url) as http:
            await http.get(probe_url, timeout=timeout)
    except RequestException as exc:
        return type(exc).__name__
    return None


async def _ready(
    line: MihomoLine, probe_url: str, timeout: float, probe: Callable[[str, str, float], Awaitable[str | None]]
) -> str | None:
    """等到线路真的通了; 返回没通的原因."""
    clock = asyncio.get_running_loop().time
    deadline = clock() + timeout
    problem: str | None = "端口没有打开"
    while line.alive and (left := deadline - clock()) > 0:
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", line.port)
        except OSError:
            await asyncio.sleep(0.1)
            continue
        writer.close()
        problem = await probe(line.url, probe_url, left)
        if problem is None:
            return None
        await asyncio.sleep(0.2)
    return f"{problem}, {line.said()}" if line.alive else f"mihomo 一启动就退出了: {line.said()}"


@asynccontextmanager
async def mihomo_line(
    program: str,
    node_file: str,
    home: Path,
    probe_url: str,
    *,
    timeout: float = _READY_S,
    resolve: Callable[[str], Awaitable[list[str]]] = node_addresses,
    probe: Callable[[str, str, float], Awaitable[str | None]] = fetch_through,
) -> AsyncGenerator[MihomoLine | None]:
    """``home`` 只放这条线路的文件, 每条线路各用一个. 就绪的标准是经它能访问 ``probe_url``.

    程序与节点都没填时不起, 给空. 起不来抛 ``LineError``: 不退回别的代理, 免得悄悄变慢.
    """
    if not program and not node_file:
        yield None
        return
    if not program or not node_file:
        raise LineError("专用线路要同时填 mihomo 程序和 WireGuard 配置文件")
    node = await asyncio.to_thread(_read_node, Path(program), Path(node_file))
    problem = None
    for server in await resolve(node.host):
        line = await asyncio.to_thread(_start, Path(program), node, server, home)
        try:
            problem = await _ready(line, probe_url, timeout, probe)
            if problem is None:
                logger.info("mihomo line ready", port=line.port)
                yield line
                return
        finally:
            await asyncio.shield(asyncio.to_thread(line.close))
    raise LineError(f"专用线路连不通: {problem}")
