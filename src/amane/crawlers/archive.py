"""网页存档 (Internet Archive Wayback Machine) 的取页共用件: 查快照、取原始页、按声明解码、全局间隔.

兜底来源 (``wayback_dmm`` / ``wayback_official``) 共用. 流程固定两步: 先用可用性接口查精确网址有没有快照
(没有就一个字节的页面都不取), 有才取页; 取页走 ``<timestamp>id_/<原网址>``, 拿到存档时的原始字节,
不带存档工具栏与链接改写. 两步都直连 (``archive.org`` 不走日本出口, 见站点默认设置), 间隔不小于
``ARCHIVE_MIN_INTERVAL`` 秒, 同一出站通道上同一时刻只有一个存档请求在途; 429 / 5xx 的退避沿用 ``WebClient``.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode
from weakref import WeakKeyDictionary

from ..net.errors import FailureReason, SourceError

if TYPE_CHECKING:
    from .http import HttpClient

AVAILABLE_ENDPOINT = "https://archive.org/wayback/available"
SNAPSHOT_ROOT = "https://web.archive.org/web"
ARCHIVE_MIN_INTERVAL = 4.0
"""存档请求之间的最小间隔 (秒), 查可用性与取页共用一个计时."""

_TIMESTAMP = re.compile(r"\d{14}")
_META_CHARSET = re.compile(rb"""charset\s*=\s*["']?\s*([A-Za-z0-9_\-]+)""", re.IGNORECASE)
_FALLBACK_ENCODINGS = ("utf-8", "euc_jp", "cp932")


@dataclass(frozen=True)
class Snapshot:
    original_url: str
    timestamp: str

    @property
    def raw_url(self) -> str:
        """存档时的原始页面 (``id_``: 不带工具栏、不改写链接)."""
        return f"{SNAPSHOT_ROOT}/{self.timestamp}id_/{self.original_url}"


class ArchiveGate:
    """串行化存档请求并保证相邻请求至少隔 ``interval`` 秒."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def run[T](self, interval: float, call: Callable[[], Awaitable[T]]) -> T:
        async with self._lock:
            wait = self._last + interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                return await call()
            finally:
                self._last = time.monotonic()


_GATES: WeakKeyDictionary[Any, ArchiveGate] = WeakKeyDictionary()


def _gate_for(client: HttpClient) -> ArchiveGate:
    """同一出站通道 (``WebClient``) 的所有存档来源共用一个门."""
    key = client.web_client
    gate = _GATES.get(key)
    if gate is None:
        gate = _GATES[key] = ArchiveGate()
    return gate


async def find_snapshot(client: HttpClient, url: str) -> Snapshot | None:
    """该精确网址是否有 HTTP 200 的快照; 有则给出最近一份. 查询失败按请求错误冒泡, 没有快照返回 ``None``."""
    query = f"{AVAILABLE_ENDPOINT}?{urlencode({'url': url})}"
    data = await _gate_for(client).run(ARCHIVE_MIN_INTERVAL, lambda: client.get_json(query))
    closest = (data.get("archived_snapshots") or {}).get("closest") if isinstance(data, dict) else None
    if not isinstance(closest, dict) or not closest.get("available"):
        return None
    if str(closest.get("status")) != "200":
        return None
    timestamp = str(closest.get("timestamp") or "")
    if not _TIMESTAMP.fullmatch(timestamp):
        return None
    return Snapshot(original_url=url, timestamp=timestamp)


async def fetch_snapshot_html(client: HttpClient, snapshot: Snapshot) -> str:
    """取快照原始页并按页面声明的编码解码."""
    raw = await _gate_for(client).run(ARCHIVE_MIN_INTERVAL, lambda: client.get_bytes(snapshot.raw_url))
    if not raw:
        raise SourceError(FailureReason.EMPTY_RESPONSE, detail=snapshot.raw_url)
    return decode_html(raw)


def decode_html(raw: bytes) -> str:
    """按 BOM 与前 4 KB 里的 ``charset`` 声明解码; 声明缺失或与字节对不上时依次试 UTF-8 / EUC-JP / CP932.

    DMM 旧页可能是 EUC-JP, 声明也未必可信, 所以任何一档都按严格模式解, 对不上才换下一档, 全部失败才替换乱码.
    """
    if raw.startswith(codecs.BOM_UTF8):
        return raw[len(codecs.BOM_UTF8) :].decode("utf-8", errors="replace")
    candidates: list[str] = []
    match = _META_CHARSET.search(raw[:4096])
    if match is not None:
        declared = match.group(1).decode("ascii", errors="ignore")
        with contextlib.suppress(LookupError):
            candidates.append(codecs.lookup(declared).name)
    candidates.extend(name for name in _FALLBACK_ENCODINGS if name not in candidates)
    for name in candidates:
        try:
            return raw.decode(name)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")
