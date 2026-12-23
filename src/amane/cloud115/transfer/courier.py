"""一个文件的几种传输: 只读一段、整个下载、上传. 下载与上传的名额分开算, 按 ``lane`` 排先后."""

from __future__ import annotations

import time
from collections import deque
from typing import TYPE_CHECKING, Any, Protocol

import structlog
from curl_cffi.requests.exceptions import RequestException

from ..api import Rejected, Throttled, Unreachable
from .download import Download, refusal
from .oss import OssClient
from .slots import Lane, Slots
from .upload import Upload

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from curl_cffi.requests import AsyncSession

    from .api import TransferApi
    from .download import DownloadLink
    from .upload import Uploaded

logger = structlog.get_logger()

_TIMEOUT = 60.0
_LINK_LIFE = 600.0
"""读过包头的下载地址在这段时间内留给随后的下载用, 少向 115 要一次."""
_WINDOW = 30.0


class RemoteFile(Protocol):
    """115 上的一个文件; 盘点得到的行、目录列表里的条目都符合."""

    @property
    def id(self) -> str: ...

    @property
    def name(self) -> str: ...

    @property
    def size(self) -> int: ...

    @property
    def sha1(self) -> str | None: ...

    @property
    def pick_code(self) -> str | None: ...


class Courier(Protocol):
    @property
    def rates(self) -> tuple[float, float]:
        """现在的 (下载, 上传) 速度, 字节每秒."""
        ...

    @property
    def moved(self) -> tuple[int, int]:
        """到现在 (下载, 上传) 了多少字节."""
        ...

    async def read(self, source: RemoteFile, start: int, length: int) -> bytes:
        """文件里的一段."""
        ...

    async def download(self, source: RemoteFile, target: Path) -> None:
        """下载并核对 SHA-1, 中断后接着下. 核对不对抛 ``ChecksumMismatch``."""
        ...

    async def upload(self, path: Path, *, folder_id: str, name: str, sha1: str) -> Uploaded: ...


class Meter:
    """最近半分钟的平均速度."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._samples: deque[tuple[float, int]] = deque()
        self.total = 0

    def add(self, count: int) -> None:
        self._trim()
        self.total += count
        self._samples.append((self._clock(), count))

    def _trim(self) -> None:
        while self._samples and self._samples[0][0] < self._clock() - _WINDOW:
            self._samples.popleft()

    @property
    def rate(self) -> float:
        """字节每秒."""
        self._trim()
        return sum(count for _, count in self._samples) / _WINDOW

    def counter(self) -> Callable[[int], None]:
        """给一次传输用. 传输开始时先报一次以前已经传完的, 那一次不算速度."""
        started = False

        def count(size: int) -> None:
            nonlocal started
            if started:
                self.add(size)
            started = True

        return count


class TransferSlots:
    def __init__(self, downloads: int, uploads: int) -> None:
        self.downloads = Slots(downloads)
        self.uploads = Slots(uploads)

    def resize(self, downloads: int, uploads: int, *, yielding: bool) -> None:
        """``yielding``: 别的任务在用硬盘, 下载降到一半. 上传不降: 它读硬盘很少, 又是整件事里最慢的一步."""
        self.downloads.resize(downloads, background_limit=(downloads + 1) // 2 if yielding else None)
        self.uploads.resize(uploads)


class WebCourier:
    def __init__(
        self,
        transfer: TransferApi,
        downloads: AsyncSession[Any],
        uploads: AsyncSession[Any],
        slots: TransferSlots,
        *,
        workers: int,
        lane: Lane,
    ) -> None:
        self._transfer = transfer
        self._http = downloads
        self._oss = OssClient(uploads)
        self._slots = slots
        self._workers = workers
        self._lane = lane
        self._links: dict[str, tuple[float, DownloadLink]] = {}
        self._downloaded = Meter()
        self._uploaded = Meter()

    @property
    def rates(self) -> tuple[float, float]:
        return self._downloaded.rate, self._uploaded.rate

    @property
    def moved(self) -> tuple[int, int]:
        return self._downloaded.total, self._uploaded.total

    async def _link(self, source: RemoteFile) -> DownloadLink:
        kept = self._links.pop(source.id, None)
        if kept is not None and time.monotonic() - kept[0] < _LINK_LIFE:
            return kept[1]
        if source.pick_code is None:
            raise Rejected(f"115 没有给出 {source.name} 的提取码")
        return await self._transfer.download_link(source.pick_code)

    async def read(self, source: RemoteFile, start: int, length: int) -> bytes:
        link = await self._link(source)
        headers = {**link.headers, "range": f"bytes={start}-{start + length - 1}"}
        try:
            response = await self._http.get(link.url, headers=headers, timeout=_TIMEOUT, discard_cookies=True)
        except RequestException as exc:
            raise Unreachable(f"连不上 115 的下载服务器: {type(exc).__name__}") from None
        if response.status_code in (403, 405, 429):
            facts = refusal(response.headers, response.content)
            logger.warning("cloud115 download refused", status=response.status_code, open_connections=0, **facts)
            raise Throttled("115 拒绝了下载", code=response.status_code)
        if response.status_code != 206:
            raise Rejected("115 没有按要求给出文件的一段", code=response.status_code)
        self._links[source.id] = (time.monotonic(), link)
        return response.content

    async def download(self, source: RemoteFile, target: Path) -> None:
        await Download(
            self._http,
            lambda: self._link(source),
            target,
            size=source.size,
            sha1=source.sha1 or "",
            slots=self._slots.downloads,
            lane=self._lane,
            workers=self._workers,
            on_bytes=self._downloaded.counter(),
        ).run()

    async def upload(self, path: Path, *, folder_id: str, name: str, sha1: str) -> Uploaded:
        return await Upload(
            self._transfer,
            self._oss,
            path,
            folder_id=folder_id,
            name=name,
            sha1=sha1,
            slots=self._slots.uploads,
            lane=self._lane,
            on_bytes=self._uploaded.counter(),
        ).run()
