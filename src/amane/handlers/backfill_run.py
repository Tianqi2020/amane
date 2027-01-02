"""(fork) 人发起的一次缺项补问: 是否在进行、发起时填的每天份额.

份额只由发起人填 (界面或接口), 可以不填; 程序和设置里没有默认值. 不填时只受各站自己的间隔与上限约束.
存在数据目录里, 重启后照旧, 直到停止. 设置 ``scraping.online_backfill`` (默认关) 是另一回事: 开了程序自己一直补问.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from pathlib import Path

    from ..config.manager import HotSettings

logger = structlog.get_logger()

FILE_NAME = "online_backfill_run.json"


@dataclass(frozen=True)
class BackfillRun:
    daily_share: int | None = None
    """没设每天上限的登录站, 补问每天最多发几次; ``None`` = 不另设份额."""


_path: Path | None = None
_run: BackfillRun | None = None


def configure(data_dir: Path | None) -> None:
    """指定存盘位置并读回上次没停的那一次; 文件读不懂按没在进行处理 (宁可不问)."""
    global _path, _run  # noqa: PLW0603 进程级的补跑状态, 启动时装配、处理器与接口共用
    _path = data_dir / FILE_NAME if data_dir is not None else None
    _run = None
    if _path is None:
        return
    try:
        share = json.loads(_path.read_text("utf-8"))["daily_share"]
        _run = BackfillRun(None if share is None else int(share))
    except FileNotFoundError:
        return
    except OSError, ValueError, KeyError, TypeError:
        logger.warning("online backfill run state unreadable, not running", path=str(_path))


def load() -> BackfillRun | None:
    return _run


def start(daily_share: int | None) -> None:
    """先写文件再改内存: 写不下去时抛出, 进行状态保持原样."""
    global _run  # noqa: PLW0603 进程级的补跑状态, 启动时装配、处理器与接口共用
    run = BackfillRun(daily_share)
    if _path is not None:
        temp = _path.with_suffix(".tmp")
        temp.write_text(json.dumps(asdict(run)), "utf-8")
        temp.replace(_path)
    logger.info(
        "online backfill started",
        daily_share=daily_share,
        was_running=_run is not None,
        previous_daily_share=_run.daily_share if _run else None,
    )
    _run = run


def stop() -> None:
    """先删文件再改内存: 删不掉时抛出, 仍是进行中 (与重启后读回的一致)."""
    global _run  # noqa: PLW0603 进程级的补跑状态, 启动时装配、处理器与接口共用
    if _path is not None:
        _path.unlink(missing_ok=True)
    logger.info("online backfill stopped", was_running=_run is not None, daily_share=_run.daily_share if _run else None)
    _run = None


def active(hot: HotSettings) -> bool:
    """可补项要不要问: 设置开着自动补问, 或人发起的那一次还没停."""
    return hot.scraping.online_backfill or _run is not None
