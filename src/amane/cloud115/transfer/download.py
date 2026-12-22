"""从 115 下载一个文件: 分段并行、断点续传, 全部写完后核对大小与 SHA-1.

下载内容写进 ``<目标>.part``, 已写完的分段记在 ``<目标>.part.json``; 核对通过才改名为目标文件.
核对不通过时两者都删除并抛 ``ChecksumMismatch``, 由调用方决定是否重新下载.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import structlog
from curl_cffi.requests.exceptions import RequestException
from pydantic import BaseModel, ValidationError

from ..api import Cloud115Error, Rejected, Throttled, Unreachable

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from pathlib import Path
    from typing import BinaryIO

    from curl_cffi.requests import AsyncSession

    from .slots import Lane, Slots

logger = structlog.get_logger()

SEGMENT_BYTES = 64 * 1024 * 1024
RETRY_WAITS = (2.0, 5.0, 15.0, 45.0, 90.0)
"""一段连续几次没有进展时, 每次重连之前等待的秒数; 有进展就从头计."""
_TIMEOUT = (15.0, 45.0)
_WRITE_BYTES = 1024 * 1024
_HASH_BYTES = 4 * 1024 * 1024
_CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")
_LINK_EXPIRED = frozenset({401, 403, 404, 410})


class ChecksumMismatch(Cloud115Error):
    """传完的内容与 115 记录的 SHA-1 不一致."""


@dataclass(frozen=True, slots=True)
class DownloadLink:
    url: str
    headers: dict[str, str]
    """取地址时用的 User-Agent 与 115 随地址下发的 cookie; 下载时必须原样带上."""


class _Progress(BaseModel):
    size: int
    sha1: str
    segment: int
    done: list[int] = []


@dataclass(slots=True)
class _Cursor:
    """一段里下一个要写的位置."""

    position: int
    end: int


class _LinkHolder:
    """多个分段共用一个下载地址. 地址失效时只重新取一次, 取到新地址仍被拒绝则按风控处理."""

    def __init__(self, fetch: Callable[[], Awaitable[DownloadLink]]) -> None:
        self._fetch = fetch
        self._lock = asyncio.Lock()
        self._link: DownloadLink | None = None
        self._good = False
        self.generation = 0

    async def get(self) -> tuple[DownloadLink, int]:
        async with self._lock:
            if self._link is None:
                self._link = await self._fetch()
                self.generation += 1
                self._good = False
            return self._link, self.generation

    def worked(self, generation: int) -> None:
        if generation == self.generation:
            self._good = True

    def refused(self, generation: int, status: int) -> None:
        if generation != self.generation:
            return
        if not self._good:
            raise Throttled("115 拒绝了下载", code=status)
        self._link = None
        self._good = False


async def file_sha1(path: Path) -> str:
    def digest() -> str:
        value = hashlib.sha1(usedforsecurity=False)
        with path.open("rb") as handle:
            while chunk := handle.read(_HASH_BYTES):
                value.update(chunk)
        return value.hexdigest().upper()

    return await asyncio.to_thread(digest)


def _load(path: Path, part: Path, fresh: _Progress) -> _Progress:
    """接着上次的进度. 文件变了、分段大小变了或半成品不在时从头下载."""
    try:
        saved = _Progress.model_validate_json(path.read_bytes())
        intact = part.stat().st_size == fresh.size
    except OSError, ValidationError:
        return fresh
    same = (saved.size, saved.sha1, saved.segment) == (fresh.size, fresh.sha1, fresh.segment)
    return saved if same and intact else fresh


def _save(path: Path, progress: _Progress) -> None:
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(progress.model_dump_json(), encoding="utf-8")
    temp.replace(path)


def _allocate(part: Path, size: int) -> None:
    with part.open("wb") as handle:
        handle.truncate(size)


class Download:
    def __init__(
        self,
        http: AsyncSession[Any],
        fetch_link: Callable[[], Awaitable[DownloadLink]],
        target: Path,
        *,
        size: int,
        sha1: str,
        slots: Slots,
        lane: Lane,
        workers: int = 5,
        segment: int = SEGMENT_BYTES,
        on_bytes: Callable[[int], None] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._http = http
        self._link = _LinkHolder(fetch_link)
        self._target = target
        self._part = target.with_name(target.name + ".part")
        self._state = target.with_name(target.name + ".part.json")
        self._size = size
        self._sha1 = sha1.upper()
        self._slots = slots
        self._lane = lane
        self._workers = workers
        self._segment = segment
        self._on_bytes = on_bytes
        self._sleep = sleep
        self._progress = _Progress(size=size, sha1=self._sha1, segment=segment)

    async def run(self) -> Path:
        await asyncio.to_thread(self._prepare)
        done = set(self._progress.done)
        todo = [index for index in range(-(-self._size // self._segment)) if index not in done]
        if self._on_bytes is not None:
            self._on_bytes(sum(self._length(index) for index in done))
        queue = iter(todo)
        saving = asyncio.Lock()

        async def worker() -> None:
            for index in queue:
                async with self._slots.take(self._lane):
                    await self._fetch(index)
                self._progress.done.append(index)
                async with saving:
                    await asyncio.to_thread(_save, self._state, self._progress.model_copy(deep=True))

        tasks = [asyncio.create_task(worker()) for _ in range(min(self._workers, len(todo)))]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        await self._verify()
        return self._target

    def _prepare(self) -> None:
        self._target.parent.mkdir(parents=True, exist_ok=True)
        self._progress = _load(self._state, self._part, self._progress)
        if not self._progress.done:
            _allocate(self._part, self._size)

    def discard(self) -> None:
        self._part.unlink(missing_ok=True)
        self._state.unlink(missing_ok=True)

    async def _verify(self) -> None:
        actual = await file_sha1(self._part)
        if actual != self._sha1:
            await asyncio.to_thread(self.discard)
            raise ChecksumMismatch("下载的内容与 115 上的不一致")
        await asyncio.to_thread(self._part.replace, self._target)
        await asyncio.to_thread(self._state.unlink, missing_ok=True)

    def _length(self, index: int) -> int:
        return min(self._segment, self._size - index * self._segment)

    def _open_part(self) -> BinaryIO:
        return self._part.open("r+b")

    async def _fetch(self, index: int) -> None:
        start = index * self._segment
        cursor = _Cursor(start, start + self._length(index))
        failures = 0
        handle = await asyncio.to_thread(self._open_part)
        try:
            while True:
                before = cursor.position
                problem = await self._stream(handle, cursor)
                if problem is None:
                    return
                failures = 0 if cursor.position > before else failures
                if failures >= len(RETRY_WAITS):
                    raise Unreachable(f"下载中断: {problem}")
                logger.info(
                    "cloud115 download interrupted", problem=problem, position=cursor.position, attempt=failures + 1
                )
                await self._sleep(RETRY_WAITS[failures])
                failures += 1
        finally:
            await asyncio.to_thread(handle.close)

    async def _stream(self, handle: BinaryIO, cursor: _Cursor) -> str | None:
        """从 ``cursor`` 处接着读并写盘. 读完整段返回 ``None``, 否则返回中断的原因."""
        link, generation = await self._link.get()
        headers = {
            **link.headers,
            "range": f"bytes={cursor.position}-{cursor.end - 1}",
            "accept-encoding": "identity",
        }
        try:
            async with self._http.stream("GET", link.url, headers=headers, timeout=_TIMEOUT) as response:
                status = response.status_code
                if status in _LINK_EXPIRED:
                    self._link.refused(generation, status)
                    return f"HTTP {status}"
                if status in (405, 429):
                    raise Throttled("115 拒绝了下载", code=status)
                if status >= 500:
                    return f"HTTP {status}"
                self._check_range(status, response.headers.get("content-range"), cursor)
                self._link.worked(generation)
                await self._write(handle, cursor, response.aiter_content())
        except RequestException as exc:
            return type(exc).__name__
        return None if cursor.position == cursor.end else "连接提前结束"

    def _check_range(self, status: int, value: str | None, cursor: _Cursor) -> None:
        if status == 200 and cursor.position == 0 and cursor.end == self._size:
            return
        matched = _CONTENT_RANGE.fullmatch((value or "").strip()) if status == 206 else None
        if matched is None:
            raise Rejected("115 没有按请求的位置返回内容", code=status)
        if (int(matched[1]), int(matched[3])) != (cursor.position, self._size):
            raise Rejected("115 返回的位置或文件大小不对", code=status)

    async def _write(self, handle: BinaryIO, cursor: _Cursor, chunks: AsyncIterator[bytes]) -> None:
        pending = bytearray()

        async def flush() -> None:
            data = bytes(pending[: cursor.end - cursor.position])
            pending.clear()
            if not data:
                return
            await asyncio.to_thread(_write_at, handle, cursor.position, data)
            cursor.position += len(data)
            if self._on_bytes is not None:
                self._on_bytes(len(data))

        try:
            async for chunk in chunks:
                pending += chunk
                if len(pending) >= _WRITE_BYTES:
                    await flush()
        finally:
            # 中断时已收到的部分也写盘, 重连后从其后接着读
            await flush()


def _write_at(handle: BinaryIO, position: int, data: bytes) -> None:
    handle.seek(position)
    handle.write(data)
    handle.flush()
