"""从 115 下载一个文件: 分段并行、断点续传, 全部写完后核对大小与 SHA-1.

下载内容写进 ``<目标>.part``, 已写完的分段记在 ``<目标>.part.json``; 核对通过才改名为目标文件.
核对不通过时两者都删除并抛 ``ChecksumMismatch``, 由调用方决定是否重新下载.

115 限制同一个下载地址同时打开几次, 超过的连接收到 403, 与地址失效、风控的应答相同. 所以一个文件的连接数以地址里写明的为准;
还有别的连接开着时收到 403, 只减少连接数, 不当成风控.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

import structlog
from curl_cffi.requests.exceptions import RequestException
from pydantic import BaseModel, ValidationError

from ..api import Cloud115Error, Rejected, Throttled, Unreachable
from .slots import Lane, Slots

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterable, Mapping
    from pathlib import Path
    from typing import BinaryIO

    from curl_cffi.requests import AsyncSession, Response

logger = structlog.get_logger()

SEGMENT_BYTES = 64 * 1024 * 1024
RETRY_WAITS = (2.0, 5.0, 15.0, 45.0, 90.0)
"""一段连续几次没有进展时, 每次重连之前等待的秒数; 有进展就从头计."""
_TIMEOUT = (15.0, 45.0)
_WRITE_BYTES = 1024 * 1024
_HASH_BYTES = 4 * 1024 * 1024
_CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")
_LINK_EXPIRED = frozenset({401, 403, 404, 410})
_CONNECTIONS = 2
"""地址里没写能同时打开几次时用的连接数: 实测开五条只有两条拿到数据."""
_REFUSAL_CHARS = 300
_ADDRESS_QUERY = re.compile(r"\?[^\s\"'<>]+")


class ChecksumMismatch(Cloud115Error):
    """传完的内容与 115 记录的 SHA-1 不一致."""


@dataclass(frozen=True, slots=True)
class DownloadLink:
    url: str
    headers: dict[str, str]
    """取地址时用的 User-Agent 与 115 随地址下发的 cookie; 下载时必须原样带上."""

    @property
    def open_limit(self) -> int | None:
        """115 允许同时打开几次 (地址里的参数 ``c``), 0 = 不限, 空 = 没写."""
        value = parse_qs(urlsplit(self.url).query).get("c", [""])[0]
        return int(value) if value.isdecimal() else None

    def connections(self, wanted: int) -> int:
        limit = _CONNECTIONS if self.open_limit is None else self.open_limit
        return min(wanted, limit) if limit else wanted


def refusal(headers: Mapping[str, str | None], body: bytes) -> dict[str, str]:
    """被拒绝时的应答, 写进日志用来分辨原因. 不含 cookie 与地址里的参数."""
    kept = "; ".join(f"{name}: {value}" for name, value in headers.items() if "cookie" not in name.lower())
    text = body[: _REFUSAL_CHARS * 4].decode(errors="replace")
    return {
        "headers": _ADDRESS_QUERY.sub("?…", kept),
        "body": _ADDRESS_QUERY.sub("?…", " ".join(text.split()))[:_REFUSAL_CHARS],
    }


class _Progress(BaseModel):
    size: int
    sha1: str
    segment: int
    done: list[int] = []


@dataclass(slots=True, eq=False)
class _Cursor:
    """一段里下一个要写的位置."""

    position: int
    end: int


class _LinkHolder:
    """多个分段共用一个下载地址. 地址失效时只重新取一次, 取到新地址仍被拒绝则按风控处理."""

    def __init__(self, fetch: Callable[[], Awaitable[DownloadLink]], on_new: Callable[[DownloadLink], None]) -> None:
        self._fetch = fetch
        self._on_new = on_new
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
                self._on_new(self._link)
            return self._link, self.generation

    def in_use(self, generation: int) -> bool:
        return self._link is not None and generation == self.generation

    def worked(self, generation: int) -> None:
        if generation == self.generation:
            self._good = True

    def refused(self, generation: int, status: int) -> None:
        if not self.in_use(generation):  # 同一个旧地址的另一条连接已经报过
            return
        if not self._good:
            raise Throttled("115 拒绝了下载", code=status)
        self._link = None
        self._good = False


async def run_together(jobs: Iterable[Coroutine[Any, Any, object]]) -> None:
    """同时进行. 有一个出错就取消其余的, 等它们都停下再抛出那个错误."""
    tasks = [asyncio.create_task(job) for job in jobs]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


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
        self._link = _LinkHolder(fetch_link, self._allow)
        self._target = target
        self._part = target.with_name(target.name + ".part")
        self._state = target.with_name(target.name + ".part.json")
        self._size = size
        self._sha1 = sha1.upper()
        self._slots = slots
        self._lane = lane
        self._workers = workers
        """最多几条连接; 收到「开得太多」的 403 后调低, 换了地址也不再调回去."""
        self._connections = Slots(1)
        """这个文件能同时开几条连接, 拿到地址后才知道."""
        self._open: set[_Cursor] = set()
        """开着的连接, 被拒绝的不算."""
        self._throttled: Throttled | None = None
        """已被风控: 其余分段要稍后才被取消, 这期间让出来的名额不能再拿去连接."""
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
                await self._fetch(index)
                self._progress.done.append(index)
                async with saving:
                    await asyncio.to_thread(_save, self._state, self._progress.model_copy(deep=True))

        await run_together(worker() for _ in range(min(self._workers, len(todo))))
        await self._verify()
        return self._target

    def _allow(self, link: DownloadLink) -> None:
        self._connections.resize(link.connections(self._workers))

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
                # 先等这个文件的连接, 再占全部传输共用的名额: 等前者时不占后者
                async with self._connections.take(Lane.USER), self._slots.take(self._lane):
                    problem = await self._connect(handle, cursor)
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

    async def _connect(self, handle: BinaryIO, cursor: _Cursor) -> str | None:
        if self._throttled is not None:
            raise self._throttled
        self._open.add(cursor)
        try:
            return await self._stream(handle, cursor)
        except Throttled as exc:
            self._throttled = exc
            raise
        finally:
            self._open.discard(cursor)

    async def _refused(self, response: Response, generation: int, cursor: _Cursor) -> None:
        self._open.discard(cursor)
        status, others = response.status_code, len(self._open)
        crowded = status == 403 and others > 0 and self._link.in_use(generation)
        if crowded:
            # 地址真的失效时, 等别的连接传完后单独再试还是 403, 那时再换地址
            self._workers = others
            self._connections.resize(others)
        try:
            body = await anext(aiter(response.aiter_content()), b"")
        except RequestException:
            body = b""
        logger.warning(
            "cloud115 download refused", status=status, open_connections=others, **refusal(response.headers, body)
        )
        if not crowded:
            self._link.refused(generation, status)

    async def _stream(self, handle: BinaryIO, cursor: _Cursor) -> str | None:
        """从 ``cursor`` 处接着读并写盘. 读完整段返回 ``None``, 否则返回中断的原因."""
        link, generation = await self._link.get()
        headers = {
            **link.headers,
            "range": f"bytes={cursor.position}-{cursor.end - 1}",
            "accept-encoding": "identity",
        }
        try:
            # 下载服务器自己设的 cookie 不留: 留下的话, 下一次请求会和地址的 cookie 一起发出去
            async with self._http.stream(
                "GET", link.url, headers=headers, timeout=_TIMEOUT, discard_cookies=True
            ) as response:
                status = response.status_code
                if status in _LINK_EXPIRED:
                    await self._refused(response, generation, cursor)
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
