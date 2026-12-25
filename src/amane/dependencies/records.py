"""(fork) 各程序选用的版本与最近一次检查的结果, 保存在 ``{data_dir}/tools/versions.json``.

与程序文件放在同一个文件夹: 数据管理页清除工具后, 选用的版本随之回到项目固定的版本.
"""

from __future__ import annotations

import threading
import time
from contextlib import suppress
from datetime import datetime
from typing import TYPE_CHECKING

import structlog
from pydantic import BaseModel, Field, ValidationError

from ..db.backup_files import replace_with_retry  # (fork)
from .base import DependencyError

if TYPE_CHECKING:
    from pathlib import Path

logger = structlog.get_logger()

_FILE = "versions.json"
_BUSY = "版本记录 versions.json 读写不了 (正被别的程序占用, 或没有权限), 版本没有改动, 请稍后再试"


class Choice(BaseModel):
    version: str | None = None
    """更新到的版本; 空 = 项目固定的版本."""
    previous: str | None = None
    """更新之前的版本, 供退回."""
    skipped: str | None = None
    """用户退回过或试运行没通过的版本: 自动更新不再选用, 出了更新的版本才继续."""


class Check(BaseModel):
    checked_at: datetime
    latest: str | None = None
    url: str | None = None
    """新版的说明页或下载页."""
    problem: str | None = None
    """没查到的原因."""


class Records(BaseModel):
    checked_at: datetime | None = None
    """最近一次全部检查的时间."""
    choices: dict[str, Choice] = Field(default_factory=dict)
    checks: dict[str, Check] = Field(default_factory=dict)

    def choice(self, name: str) -> Choice:
        return self.choices.get(name) or Choice()


def tools_dir(data_dir: Path) -> Path:
    return data_dir.absolute() / "tools"


def read_records(data_dir: Path) -> Records:
    """(同步) 没有或内容损坏时返回空记录: 一律使用项目固定的版本."""
    path = tools_dir(data_dir) / _FILE
    try:
        return Records.model_validate_json(path.read_bytes())
    except FileNotFoundError, NotADirectoryError:
        return Records()
    except (OSError, ValidationError) as exc:
        logger.warning("dependency records unreadable", problem=type(exc).__name__)
        return Records()


class RecordBook:
    """记录的唯一写入口: 几项同时更新时不互相覆盖."""

    def __init__(self, data_dir: Path) -> None:
        self._data_dir = data_dir
        self._lock = threading.Lock()

    def read(self) -> Records:
        """(同步)"""
        return read_records(self._data_dir)

    def choose(self, name: str, choice: Choice) -> None:
        """(同步)"""
        with self._lock:
            records = self._read_for_update()
            records.choices[name] = choice
            self._write(records)

    def checked(self, checks: dict[str, Check], at: datetime | None) -> None:
        """(同步) ``at`` 为空 = 只检查了其中几项, 不改全部检查的时间."""
        with self._lock:
            records = self._read_for_update()
            records.checks |= checks
            records.checked_at = at or records.checked_at
            self._write(records)

    def _read_for_update(self) -> Records:
        """(同步) (fork) 改之前的读取: 文件在、只是暂时打不开时不能当成空记录, 否则写回去会丢掉别的项."""
        path = tools_dir(self._data_dir) / _FILE
        for attempt in range(3):
            try:
                path.read_bytes()
                break
            except FileNotFoundError, NotADirectoryError:
                break
            except OSError as exc:
                if attempt == 2:
                    raise DependencyError(_BUSY) from exc
                time.sleep(0.2)
        return self.read()

    def _write(self, records: Records) -> None:
        path = tools_dir(self._data_dir) / _FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(".tmp")
        try:
            partial.write_text(records.model_dump_json(indent=1), encoding="utf-8")
            replace_with_retry(partial, path)  # (fork) 页面正在读这份记录时, Windows 上改名会被拒
        except OSError as exc:
            with suppress(OSError):
                partial.unlink(missing_ok=True)
            raise DependencyError(_BUSY) from exc
