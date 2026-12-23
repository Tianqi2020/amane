"""(fork) mihomo 程序本身: 固定版本, 首次使用时从官方发布页下载到 ``{data_dir}/tools/mihomo/``, 核对 SHA-256 后才使用.

换版本时改 ``VERSION`` 与 ``PACKAGES`` 里的校验值. 不跟随「最新版」: 配置写法随版本变, 换了要重新实测.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import platform
import sys
import weakref
import zipfile
import zlib
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

import structlog
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException

from ..sr.tool import normalize_arch
from .mihomo_line import LineError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping
    from pathlib import Path

logger = structlog.get_logger()

VERSION = "1.19.35"
_DOWNLOAD_S = 600


@dataclass(frozen=True, slots=True)
class Package:
    build: str
    """文件名里版本号之前的部分. x86_64 一律用 compatible: 普通版在旧 CPU 上起不来."""
    sha256: str

    @property
    def url(self) -> str:
        suffix = "zip" if self.build.startswith("windows") else "gz"
        release = "https://github.com/MetaCubeX/mihomo/releases/download"
        return f"{release}/v{VERSION}/mihomo-{self.build}-v{VERSION}.{suffix}"


PACKAGES: Mapping[tuple[str, str], Package] = {
    ("win32", "x86_64"): Package(
        "windows-amd64-compatible", "ef7dd4dfd66a3c0f89325b6a69a946ca0962f5419c2e35df70d64647cde5dc6a"
    ),
    ("win32", "aarch64"): Package("windows-arm64", "1c97ca17a867bad9a5052cb3a3e2773c7ae6da814acb662c6047549ed7c243d2"),
    ("linux", "x86_64"): Package(
        "linux-amd64-compatible", "798912cbd19709af3851cfa774870c60750f6475d78dbf3379b56c68cd81ed6f"
    ),
    ("linux", "aarch64"): Package("linux-arm64", "c905e5b269be631c0b0335ea23e26693d168f01ffc6bedcd818f6e7fa86fcf94"),
    ("darwin", "x86_64"): Package(
        "darwin-amd64-compatible", "59d6ff6d2e9d38ea5716e430edb400c3492eafb4e9e3eda6b3d933dd5f6f6147"
    ),
    ("darwin", "aarch64"): Package("darwin-arm64", "82964a173f0c8741e22cf361dd9b78da1e8840c02ec0a1af6b5aa849a684aed7"),
}
"""(``sys.platform``, 架构) → 官方包."""

_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()
"""几处同时要用时只下载一次."""


def _lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _LOCKS.get(loop)
    if lock is None:
        lock = _LOCKS[loop] = asyncio.Lock()
    return lock


def program_path(data_dir: Path) -> Path:
    name = "mihomo.exe" if sys.platform == "win32" else "mihomo"
    return data_dir.absolute() / "tools" / "mihomo" / VERSION / name


async def fetch_package(url: str, proxy: str | None) -> bytes:
    async with AsyncSession(proxy=proxy) as http:
        reply = await http.get(url, timeout=_DOWNLOAD_S)
    reply.raise_for_status()
    return reply.content


async def ensure_mihomo(
    data_dir: Path,
    proxy: str | None = None,
    *,
    package: Package | None = None,
    fetch: Callable[[str, str | None], Awaitable[bytes]] = fetch_package,
) -> Path:
    """程序的位置; 还没有就下载. 先经 ``proxy``, 不通再直连. 下载不到或内容不对抛 ``LineError``."""
    path = program_path(data_dir)
    async with _lock():
        if await asyncio.to_thread(path.is_file):
            return path
        package = package or PACKAGES.get((sys.platform, normalize_arch(platform.machine())))
        if package is None:
            raise LineError(f"mihomo 没有适合这台机器的版本: {sys.platform} {platform.machine()}")
        logger.info("downloading mihomo", url=package.url)
        content = await _download(package.url, proxy, fetch)
        found = await asyncio.to_thread(lambda: hashlib.sha256(content).hexdigest())
        if found != package.sha256:
            raise LineError(f"下载的 mihomo {VERSION} 与官方的校验值不一致, 没有使用: 多半是下载被代理或网关改过")
        await asyncio.to_thread(_install, content, path)
        logger.info("mihomo ready", path=str(path))
    return path


async def _download(url: str, proxy: str | None, fetch: Callable[[str, str | None], Awaitable[bytes]]) -> bytes:
    problem = ""
    for through in dict.fromkeys((proxy or None, None)):
        try:
            return await fetch(url, through)
        except RequestException as exc:
            status = exc.response.status_code if exc.response is not None else None
            problem = f"HTTP {status}" if status else type(exc).__name__
    raise LineError(f"下载 mihomo {VERSION} 失败 ({problem}). 要能访问 github.com: 检查网络或全局代理后再试")


def _install(content: bytes, path: Path) -> None:
    """(同步) 先写临时文件再改名, 中断时不留下半个程序."""
    try:
        program = _unpack(content)
    except OSError, EOFError, zlib.error, zipfile.BadZipFile:
        raise LineError("mihomo 的压缩包打不开: 不完整或格式不对") from None
    partial = path.with_suffix(".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        partial.write_bytes(program)
        partial.chmod(0o755)
        partial.replace(path)
    except OSError as exc:
        with suppress(OSError):
            partial.unlink(missing_ok=True)
        raise LineError(f"mihomo 下载好了但放不进数据文件夹: {exc.strerror or type(exc).__name__}") from None


def _unpack(content: bytes) -> bytes:
    """Windows 的包是只有一个文件的 zip, 其余是单个文件的 gz."""
    if not zipfile.is_zipfile(io.BytesIO(content)):
        return gzip.decompress(content)
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        names = [name for name in archive.namelist() if name.lower().endswith(".exe")]
        if len(names) != 1:
            raise zipfile.BadZipFile("要有且只有一个程序")
        return archive.read(names[0])
