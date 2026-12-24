"""(fork) 「下到了但不采用」的记录: 占位图、水印图、太小的图、网页当图片. 记住网址、当时的结论与判定规则版本, 下次直接沿用, 不再下载.

重新下一次的条件: 规则版本变了 (改了判定规则就提高 ``RULE_VERSION``); 拒收满 ``RETRY_DAYS`` 天 (调用方还来要这张图, 就是仍缺);
用户手动要求不用缓存重新取图 (``retry_scope``); 或用户把这份内容判成了正常图.
记录存数据目录的 ``image_rejections.json``, 合并写盘.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Generator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["RETRY_DAYS", "RULE_VERSION", "Rejection", "RejectionLedger", "retry_requested", "retry_scope"]

logger = structlog.get_logger()

RULE_VERSION = 1
"""占位图 / 水印 / 尺寸判定规则的版本."""
RETRY_DAYS = 30
_FILE = "image_rejections.json"
_FLUSH_SECONDS = 5.0

_retry: ContextVar[bool] = ContextVar("amane_retry_rejected_images", default=False)


@contextmanager
def retry_scope(active: bool = True) -> Generator[None]:
    """这段里取图不沿用拒收记录 (用户要求不用缓存重新取)."""
    token = _retry.set(active)
    try:
        yield
    finally:
        _retry.reset(token)


def retry_requested() -> bool:
    return _retry.get()


@dataclass(frozen=True)
class Rejection:
    check: str
    """给调用方的结论 (``resource_store.CHECK_*``)."""
    reason: str
    stamped: bool = False
    sha256: str | None = None
    version: int = RULE_VERSION
    at: float = 0.0


class RejectionLedger:
    def __init__(self, data_dir: Path) -> None:
        self._path = data_dir / _FILE
        self._items: dict[str, Rejection] = {}
        self._dirty = False
        self._handle: asyncio.TimerHandle | None = None
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            self._items = {url: Rejection(**item) for url, item in raw.items()}
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, AttributeError) as e:
            logger.warning("cannot read image rejections", error=f"{type(e).__name__}: {e}")

    def lookup(self, url: str) -> Rejection | None:
        """仍然有效的拒收记录; 过期或规则版本不同返回 ``None``."""
        item = self._items.get(url)
        if item is None or item.version != RULE_VERSION or time.time() - item.at >= RETRY_DAYS * 86400:
            return None
        return item

    def note(self, url: str, check: str, reason: str, *, stamped: bool = False, sha256: str | None = None) -> None:
        self._items[url] = Rejection(check, reason, stamped, sha256, RULE_VERSION, time.time())
        self._changed()

    def forget(self, url: str) -> None:
        if self._items.pop(url, None) is not None:
            self._changed()

    def _changed(self) -> None:
        self._dirty = True
        if self._handle is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.flush()
            return
        self._handle = loop.call_later(_FLUSH_SECONDS, self.flush)

    def flush(self) -> None:
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None
        if not self._dirty:
            return
        self._dirty = False
        tmp = self._path.with_name(f"{_FILE}.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps({u: asdict(r) for u, r in self._items.items()}), encoding="utf-8")
            tmp.replace(self._path)
        except OSError as e:
            logger.warning("cannot save image rejections", error=f"{type(e).__name__}: {e}")
            with suppress(OSError):
                tmp.unlink(missing_ok=True)
