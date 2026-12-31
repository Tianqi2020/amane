"""(fork) 「下到了但不采用」的记录: 占位图、水印图、太小的图、网页当图片. 记住网址、当时的结论与判定规则版本, 下次直接沿用, 不再下载.

重新下一次的条件: 规则版本变了 (改了判定规则就提高 ``RULE_VERSION``); 拒收满 ``RETRY_DAYS`` 天 (调用方还来要这张图, 就是仍缺);
用户手动要求不用缓存重新取图 (``retry_scope``); 或用户把这份内容判成了正常图.
记录存数据目录的 ``image_rejections.json``, 合并写盘.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from collections.abc import Generator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from pathlib import Path

__all__ = [
    "NEW_PLACEHOLDER_DAYS",
    "RETRY_DAYS",
    "RULE_VERSION",
    "Rejection",
    "RejectionLedger",
    "placeholder_retry_days",
    "release_scope",
    "retry_requested",
    "retry_scope",
]

logger = structlog.get_logger()

RULE_VERSION = 1
"""占位图 / 水印 / 尺寸判定规则的版本."""
RETRY_DAYS = 30
NEW_PLACEHOLDER_DAYS = 3
"""新片 (发行 ``NEW_RELEASE_DAYS`` 天内, 或发行日不详) 的占位图隔这么久就再试: 正式封面随时会换上."""
NEW_RELEASE_DAYS = 90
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


_release: ContextVar[str | None] = ContextVar("amane_image_release", default=None)


@contextmanager
def release_scope(release: str | None) -> Generator[None]:
    """这段里取的是发行日为 ``release`` 的那部片的图."""
    token = _release.set(release)
    try:
        yield
    finally:
        _release.reset(token)


def placeholder_retry_days() -> int:
    try:
        released = date.fromisoformat((_release.get() or "")[:10])
    except ValueError:
        return NEW_PLACEHOLDER_DAYS
    return NEW_PLACEHOLDER_DAYS if (datetime.now(UTC).date() - released).days <= NEW_RELEASE_DAYS else RETRY_DAYS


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
    placeholder: bool = False
    """占位图: 重试间隔看发行日."""


class RejectionLedger:
    def __init__(self, data_dir: Path) -> None:
        self._path = data_dir / _FILE
        self._items: dict[str, Rejection] = {}
        self._dirty = False
        self._handle: asyncio.TimerHandle | None = None
        self._unread = False
        """盘上有记录但还没读进来: 读进来 (或另存) 之前不覆盖它."""
        self._forgotten: set[str] = set()
        self._load()
        if self._dirty:  # 原文件另存过: 尽快改写, 免得每次启动再留一份
            self._changed()

    def _load(self) -> None:
        """把盘上的记录并进内存 (内存里较新的不动). 内容坏了的原文件另存一份 ``.bad``; 一时读不到的留着, 落盘前再读."""
        self._unread = False
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise TypeError(f"expected an object, got {type(raw).__name__}")
        except FileNotFoundError:
            return
        except OSError as e:
            logger.warning("cannot read image rejections", error=f"{type(e).__name__}: {e}")
            self._unread = True
            return
        except (ValueError, TypeError) as e:
            logger.warning("cannot read image rejections", error=f"{type(e).__name__}: {e}")
            self._set_aside()
            return
        bad = 0
        for url, item in raw.items():
            try:
                record = Rejection(**item)
            except TypeError:
                bad += 1
                continue
            if url not in self._forgotten:
                self._items.setdefault(url, record)
        if bad:
            logger.warning("bad image rejection entries skipped", count=bad)
            self._set_aside()
        else:
            self._forgotten.clear()  # 已经照它并完

    def _set_aside(self) -> None:
        """坏文件复制一份留底; 复制不成就不覆盖原文件."""
        backup = self._path.with_name(f"{_FILE}.{time.time_ns()}.bad")
        try:
            shutil.copyfile(self._path, backup)
        except OSError as e:
            logger.warning("cannot keep a copy of image rejections", error=f"{type(e).__name__}: {e}")
            self._unread = True
            return
        self._dirty = True  # 留底了, 原文件要改写
        self._forgotten.clear()
        logger.warning("image rejections copied aside", backup=str(backup))

    def lookup(self, url: str) -> Rejection | None:
        """仍然有效的拒收记录; 过期或规则版本不同返回 ``None``."""
        item = self._items.get(url)
        if item is None or item.version != RULE_VERSION:
            return None
        days = placeholder_retry_days() if item.placeholder else RETRY_DAYS
        if time.time() - item.at >= days * 86400:
            return None
        return item

    def was_placeholder(self, url: str) -> bool:
        """最后一次拒收是因为占位图 (过了重试期也算: 之后下到过正常图会 ``forget``)."""
        item = self._items.get(url)
        return item is not None and item.version == RULE_VERSION and item.placeholder

    def note(
        self,
        url: str,
        check: str,
        reason: str,
        *,
        stamped: bool = False,
        sha256: str | None = None,
        placeholder: bool = False,
    ) -> None:
        self._forgotten.discard(url)
        self._items[url] = Rejection(check, reason, stamped, sha256, RULE_VERSION, time.time(), placeholder)
        self._changed()

    def forget(self, url: str) -> None:
        if self._unread:  # 盘上那份里可能有它: 记下, 读进来时丢掉并落盘
            self._forgotten.add(url)
        if self._items.pop(url, None) is not None or self._unread:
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
        if self._unread:
            self._load()
            if self._unread:
                return
        tmp = self._path.with_name(f"{_FILE}.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps({u: asdict(r) for u, r in self._items.items()}), encoding="utf-8")
            tmp.replace(self._path)
            self._dirty = False  # 写成了才清: 没写成的下次改动或退出时再写
        except OSError as e:
            logger.warning("cannot save image rejections", error=f"{type(e).__name__}: {e}")
            with suppress(OSError):
                tmp.unlink(missing_ok=True)
