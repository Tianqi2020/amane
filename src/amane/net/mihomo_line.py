"""(fork) 专用线路: 起一个 mihomo, 把本机一个临时端口接到用户的 WireGuard 节点, 用完就停.

常见代理软件的 WireGuard 在程序内部重做一遍 TCP, 用的是 Reno: 往返时间长时, 偶尔丢包就把上传速度压得很低.
mihomo 可以换成 BBR, 同一个节点快几倍. 因此不接用户已有的代理端口, 也不改它的设置.

密钥与节点地址不写进日志、命令行与磁盘: 交给 mihomo 的配置走标准输入. 程序本身见 ``mihomo_program``.
节点域名先问公共 DNS 换成地址: 装了代理软件的电脑, 系统 DNS 常把它解析成假地址. 端口开了不代表线路通了 (节点地址错时照样开),
所以每个地址都发一个真实请求试过才算就绪.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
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
OUTPUT_LOG = "mihomo.log"
"""线路文件夹里的程序输出, 每次启动重新写, 密钥与节点地址已去掉."""
_LOG_BYTES = 1024 * 1024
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
    mtu: int = _DEFAULT_MTU

    def __post_init__(self) -> None:
        """填错的先说清楚是哪一项; mihomo 遇到错的密钥只说起不来. 说明里不带原文."""
        for name, key in (("私钥", self.private_key), ("节点公钥", self.public_key)):
            if not _is_key(key):
                raise LineError(f"WireGuard 的{name}不对: 应为 44 个字符, 以 = 结尾")
        try:
            ipaddress.IPv4Address(self.address)
        except ValueError:
            raise LineError("WireGuard 的隧道地址应为一个 IPv4 地址") from None


def _is_key(value: str) -> bool:
    try:
        return len(value) == 44 and len(base64.b64decode(value, validate=True)) == 32
    except binascii.Error, ValueError:
        return False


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
        self._log = pid_file.with_name(OUTPUT_LOG)
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        self.port = port
        self.url = f"http://127.0.0.1:{port}"

    @property
    def alive(self) -> bool:
        return self._process.poll() is None

    def _read(self) -> None:
        assert self._process.stdout is not None
        try:
            log = self._log.open("w", encoding="utf-8")
        except OSError:
            log = None
        for raw in self._process.stdout:
            line = raw.decode("utf-8", errors="replace").strip()
            self._output.append(line)
            if log is not None and log.tell() < _LOG_BYTES:
                log.write(f"{self._hide(line)}\n")
                log.flush()
        if log is not None:
            log.close()

    def said(self) -> str:
        """最后一行输出, 去掉密钥与节点地址."""
        return self._hide(next((line for line in reversed(self._output) if line), "没有输出"))

    def complaint(self) -> str | None:
        """最后一条警告或错误; 没有为空. 启动成功之类的消息不算."""
        marks = ("level=warning", "level=error", "level=fatal")
        line = next((line for line in reversed(self._output) if any(mark in line for mark in marks)), None)
        return self._hide(line) if line is not None else None

    def _hide(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text[:300]

    def close(self) -> None:
        """(同步)"""
        self._process.kill()
        self._process.wait()
        self._reader.join(timeout=2)
        self._pid_file.unlink(missing_ok=True)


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
    secrets = (node.private_key, node.public_key, node.host, server, node.address)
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
    if not line.alive:
        return f"mihomo 一启动就退出了: {line.said()}"
    return f"{problem}; {line.complaint() or '私钥不对、节点停用或网络不通都会这样'}"


@asynccontextmanager
async def mihomo_line(
    program: Path,
    node: WireGuardNode,
    home: Path,
    probe_url: str,
    *,
    timeout: float = _READY_S,
    resolve: Callable[[str], Awaitable[list[str]]] = node_addresses,
    probe: Callable[[str, str, float], Awaitable[str | None]] = fetch_through,
) -> AsyncGenerator[MihomoLine]:
    """``home`` 只放这条线路的文件, 每条线路各用一个. 就绪的标准是经它能访问 ``probe_url``.

    起不来抛 ``LineError``: 不退回别的代理, 免得悄悄变慢.
    """
    problem = None
    for server in await resolve(node.host):
        line = await asyncio.to_thread(_start, program, node, server, home)
        try:
            problem = await _ready(line, probe_url, timeout, probe)
            if problem is None:
                logger.info("mihomo line ready", port=line.port)
                yield line
                return
        finally:
            await asyncio.shield(asyncio.to_thread(line.close))
    raise LineError(f"专用线路连不通: {problem}")
