"""(fork) 依赖项用的联网: 查新版与下载. 先经全局代理, 不通再直连."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Protocol

import aiofiles
import structlog
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

logger = structlog.get_logger()

_TEXT_S = 20.0
_STALL_S = 60.0
"""下载文件不限总时间, 只限连接和多久没有新数据."""
_HEADERS = {"User-Agent": "amane"}
"""curl_cffi 默认不带 User-Agent, GitHub API 对这样的请求一律回 403."""

type Progress = Callable[[int, int | None], None]
"""(已下载的字节数, 总字节数); 总数未知时为空."""


class FetchError(Exception):
    """访问不到, 或对方返回了错误状态. 内容是原因, 不含地址."""


class Fetch(Protocol):
    async def text(self, url: str) -> str: ...

    async def file(self, url: str, target: Path, progress: Progress) -> str:
        """下载到 ``target``, 返回内容的 SHA-256 (小写十六进制)."""
        ...


def _reason(exc: RequestException) -> str:
    status = exc.response.status_code if exc.response is not None else None
    return f"HTTP {status}" if status else type(exc).__name__


class WebFetch:
    def __init__(self, proxy: Callable[[], str | None]) -> None:
        self._proxy = proxy

    async def text(self, url: str) -> str:
        async def read(http: AsyncSession) -> str:
            reply = await http.get(url, timeout=_TEXT_S)
            reply.raise_for_status()
            return reply.text

        return await self._through(read)

    async def file(self, url: str, target: Path, progress: Progress) -> str:
        async def save(http: AsyncSession) -> str:
            digest = hashlib.sha256()
            done = 0
            async with http.stream("GET", url, timeout=_STALL_S) as reply:
                reply.raise_for_status()
                length = reply.headers.get("content-length") or ""
                total = int(length) if length.isdigit() else None
                async with aiofiles.open(target, "wb") as out:
                    async for chunk in reply.aiter_content():
                        digest.update(chunk)
                        await out.write(chunk)
                        done += len(chunk)
                        progress(done, total)
            return digest.hexdigest()

        return await self._through(save)

    async def _through[T](self, action: Callable[[AsyncSession], Awaitable[T]]) -> T:
        problem = ""
        for proxy in dict.fromkeys((self._proxy() or None, None)):
            try:
                async with AsyncSession(proxy=proxy, headers=_HEADERS) as http:
                    return await action(http)
            except RequestException as exc:
                problem = _reason(exc)
        raise FetchError(problem)
