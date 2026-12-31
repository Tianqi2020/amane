"""(fork) ``app.log`` / ``request.log`` 的按大小轮转 (Q489).

和标准库 ``RotatingFileHandler`` 的区别:

- 先把当前文件改名挪开, 挪不开 (Windows 上别的进程开着它) 就这次不轮转、接着写, 不动历史文件.
  标准库是先把历史文件逐个往后挪、最后才改当前文件, 改不了时每写一行都再挪一次, 历史日志会被挤光;
- 可按天数保留 (``logging.app_log_keep_days``): 最后写入在这么多天以内的历史文件不因为个数超了而丢掉;
- 丢掉历史文件时记一行 (哪个、多大、按哪条规则), 事后查得到日志是什么时候少的.
"""

from __future__ import annotations

import os
import re
import time
from contextlib import suppress
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from collections.abc import Callable

_DAY = 86400.0


def _logger() -> structlog.stdlib.BoundLogger:
    return structlog.get_logger("amane.observability.rotation")


def backups_of(path: Path) -> dict[int, os.stat_result]:
    """``path.N`` 这些历史文件: 序号 -> 文件信息. 读不到的跳过."""
    name = re.compile(re.escape(path.name) + r"\.(\d+)")
    found: dict[int, os.stat_result] = {}
    try:
        with os.scandir(path.parent) as entries:
            for entry in entries:
                if match := name.fullmatch(entry.name):
                    try:
                        found[int(match.group(1))] = Path(entry.path).stat()
                    except OSError:
                        continue
    except OSError:
        return {}
    return found


def log_inventory(log_dir: Path) -> None:
    """启动时记一次现有的日志文件: 几个、多大、最早写到什么时候. 之后历史少了能对出是哪两次启动之间."""
    for name in ("app.log", "request.log"):
        path = log_dir / name
        files = list(backups_of(path).values())
        with suppress(OSError):
            files.append(path.stat())
        if not files:
            continue
        oldest = datetime.fromtimestamp(min(st.st_mtime for st in files), UTC)
        _logger().info(
            "log files present",
            file=name,
            files=len(files),
            bytes=sum(st.st_size for st in files),
            oldest_last_write=oldest.isoformat(),
        )


class KeepingRotatingFileHandler(RotatingFileHandler):
    def __init__(
        self,
        filename: Path,
        *,
        max_bytes: int,
        backups: int,
        keep_days: Callable[[], int] | None = None,
    ) -> None:
        super().__init__(filename, maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
        self._keep_days = keep_days
        self._blocked = False

    def _keep(self) -> int:
        try:
            return self._keep_days() if self._keep_days is not None else 0
        except Exception:  # 读设置出错不能让日志停写
            return 0

    def doRollover(self) -> None:
        if self.stream:
            self.stream.close()
            self.stream = None  # type: ignore[assignment]
        base = Path(self.baseFilename)
        parked = base.with_name(f"{base.name}.rotating")
        try:
            base.replace(parked)
        except FileNotFoundError:
            self.stream = self._open()
            return
        except OSError as exc:
            self._give_up(exc)
            return

        days = self._keep()
        cutoff = time.time() - days * _DAY
        existing = backups_of(base)
        count = self.backupCount
        if days > 0:
            count = max([count, *(index + 1 for index, st in existing.items() if st.st_mtime >= cutoff)])
        dropped: list[str] = []
        try:
            if count <= 0:
                parked.replace(base)  # 不留历史: 照标准库, 接着写同一个文件
                self.stream = self._open()
                return
            if (oldest := existing.get(count)) is not None:
                dropped.append(f"{base.name}.{count} {oldest.st_size}B over_count")
            for index in range(count - 1, 0, -1):
                if index in existing:
                    Path(f"{base}.{index}").replace(f"{base}.{index + 1}")
            parked.replace(f"{base}.1")
            if days > 0:  # 以前按天数多留的、现在超出个数又过期的
                for index, st in sorted(existing.items()):
                    if index > count and st.st_mtime < cutoff:
                        Path(f"{base}.{index}").unlink()
                        dropped.append(f"{base.name}.{index} {st.st_size}B expired")
        except OSError as exc:
            if parked.exists() and not base.exists():
                parked.replace(base)
            self._give_up(exc)
            return
        self._blocked = False
        self.stream = self._open()
        if dropped:
            _logger().info("rotated logs removed", files=dropped, backups=self.backupCount, keep_days=days)

    def _give_up(self, exc: OSError) -> None:
        """这次不轮转, 接着往当前文件写; 只提醒一次 (下一行日志还会再试)."""
        self.stream = self._open()
        if not self._blocked:
            self._blocked = True  # 先置位: 下面这行日志本身会再走到轮转
            _logger().warning("log rotation skipped, file in use", file=Path(self.baseFilename).name, error=str(exc))
