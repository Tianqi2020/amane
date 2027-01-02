"""(fork) 后台自动重试的次数存盘: 重启清零就会一直试下去 (开发版每次合入都重启)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from pathlib import Path

logger = structlog.get_logger()

FILE_NAME = "retry_counts.json"


@dataclass(frozen=True)
class RetryState:
    count: int = 0
    last: float = 0.0
    """上次重试的墙钟时间 (unix 秒)."""
    seen: tuple[int, ...] = ()
    """上次重试时的对象 id (需要「有新对象才重新计数」的用)."""
    settings: str = ""
    """上次重试时用的设置摘要 (需要「设置变了重新计数」的用)."""


class RetryCounts:
    """``path`` 为 ``None`` 时只在内存里 (测试)."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._items: dict[str, RetryState] = {}
        if path is None:
            return
        try:
            data = json.loads(path.read_text("utf-8"))
            self._items = {
                key: RetryState(int(v["count"]), float(v["last"]), tuple(v.get("seen", ())), str(v.get("settings", "")))
                for key, v in data.items()
            }
        except FileNotFoundError:
            pass
        except ValueError, KeyError, TypeError, AttributeError, OSError:
            logger.warning("retry counts unreadable, starting over", path=str(path), exc_info=True)

    def get(self, key: str) -> RetryState:
        return self._items.get(key, RetryState())

    def set(self, key: str, state: RetryState) -> None:
        self._items[key] = state
        self._save()

    def clear(self, key: str) -> None:
        if self._items.pop(key, None) is not None:
            self._save()

    def _save(self) -> None:
        if self._path is None:
            return
        data = {
            k: {"count": v.count, "last": v.last, "seen": list(v.seen), "settings": v.settings}
            for k, v in self._items.items()
        }
        temp = self._path.with_suffix(".tmp")
        temp.write_text(json.dumps(data), "utf-8")
        temp.replace(self._path)
