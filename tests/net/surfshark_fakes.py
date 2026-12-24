"""(fork) Surfshark 节点的测试替身: 假的服务器列表、不启动程序的 mihomo、可拨动的时钟."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

from curl_cffi.requests.exceptions import RequestException

from amane.net.mihomo_exits import MihomoExits
from amane.net.mihomo_line import WireGuardNode


def fake_key(text: str) -> str:
    """格式正确的假密钥: 44 个字符的 base64."""
    return base64.b64encode(text.encode().ljust(32, b"-")).decode()


PRIVATE_KEY = fake_key("FAKE-PRIVATE")
CODES = ("aa-one", "bb-two", "cc-tri", "dd-for", "ee-fiv", "ff-six", "gg-sev", "hh-ate")


def server_list(codes: Sequence[str] = CODES) -> bytes:
    """负载按给出的顺序递增, 自动挑选的结果就是这个顺序."""
    return json.dumps(
        [
            {
                "connectionName": f"{code}.example.com",
                "pubKey": fake_key(code),
                "country": code[:2],
                "countryCode": code[:2].upper(),
                "location": code[3:],
                "load": index,
                "tags": [],
            }
            for index, code in enumerate(codes)
        ]
    ).encode()


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeMihomo:
    """代替 ``mihomo_exits``: 记下每次要连接的节点. ``dead``: 连接不上的; ``addresses``: 公网 IP, 默认各不相同.
    清除 ``ready`` 后一直处于正在连接的状态."""

    def __init__(self, dead: Sequence[str] = (), addresses: dict[str, str] | None = None) -> None:
        self.dead = set(dead)
        self.addresses = addresses or {}
        self.opened: list[list[str]] = []
        self.programs: list[Path] = []
        self.keys: set[tuple[str, str]] = set()
        self.running = 0
        self.alive = True
        self.ready = asyncio.Event()
        self.ready.set()

    @staticmethod
    def url(code: str) -> str:
        return f"http://{code}.local.test:1"

    async def address(self, proxy: str, _url: str, _timeout: float) -> str:
        await self.ready.wait()
        code = proxy.removeprefix("http://").partition(".")[0]
        if code in self.dead:
            raise RequestException("timeout")
        return self.addresses.get(code, code)

    @asynccontextmanager
    async def __call__(
        self,
        program: Path,
        home: Path,
        nodes: Mapping[str, WireGuardNode],
        probe_url: str,
        *,
        stagger: float,
        probe: Callable[[str, str, float], Awaitable[str | None]],
    ) -> AsyncGenerator[MihomoExits]:
        self.opened.append(list(nodes))
        self.programs.append(program)
        self.keys |= {(node.private_key, node.address) for node in nodes.values()}
        problems = {name: await probe(self.url(name), probe_url, 1.0) for name in nodes}
        fake = self

        class Running(MihomoExits):
            @property
            def alive(self) -> bool:
                return fake.alive

        self.running += 1
        try:
            yield Running(
                None,
                {code: self.url(code) for code, problem in problems.items() if problem is None},
                {code: problem for code, problem in problems.items() if problem is not None},
            )
        finally:
            self.running -= 1
