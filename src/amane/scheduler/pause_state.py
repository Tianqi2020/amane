"""(fork) 任务引擎的暂停状态存盘: 重启后仍是暂停, 界面写明是谁、什么时候暂停的.

只记人或脚本经接口按下的暂停; 启动时「等你决定上次没做完的任务」那种暂停每次启动重新判断, 不记.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from pathlib import Path

logger = structlog.get_logger()

FILE_NAME = "worker_pause.json"


@dataclass(frozen=True)
class PauseState:
    by: str
    """``user`` (界面) / ``system`` (脚本、线程经接口)."""
    at: datetime


def load(data_dir: Path) -> PauseState | None:
    """没暂停返回 ``None``. 文件在但读不懂时按「暂停着」处理: 宁可多停一次, 不能自己跑起来."""
    path = data_dir / FILE_NAME
    try:
        raw = path.read_text("utf-8")
    except FileNotFoundError:
        return None
    try:
        data = json.loads(raw)
        return PauseState(by=str(data["by"]), at=datetime.fromisoformat(data["at"]))
    except ValueError, KeyError, TypeError:
        logger.warning("worker pause state unreadable, staying paused", path=str(path), exc_info=True)
        return PauseState(by="system", at=datetime.fromtimestamp(path.stat().st_mtime, tz=UTC))


def save(data_dir: Path, by: str) -> PauseState:
    """已经暂停着就保留最早那次的人和时间."""
    current = load(data_dir)
    if current is not None:
        return current
    state = PauseState(by=by, at=datetime.now(UTC))
    path = data_dir / FILE_NAME
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps({"by": state.by, "at": state.at.isoformat()}), "utf-8")
    temp.replace(path)
    return state


def clear(data_dir: Path) -> None:
    (data_dir / FILE_NAME).unlink(missing_ok=True)
