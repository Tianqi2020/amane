"""(fork) 启动时导入数据目录里的暂停处理清单 ``processing-holds.csv``; 须先于任何后台任务与自动重跑.

列: ``number``、``reason``、``note``. 整份校验通过才导入 (缺列、空番号、原因不认识、编码错都算坏), 成功后改名;
文件坏了就记下错误: 之后刮削、整理等读标记会抛异常停下, 自动重跑不启动. 日志只写条数与原因类别, 不写番号.
"""

from __future__ import annotations

import asyncio
import csv
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import structlog

from ..db.holds import HoldReason, match_keys
from ..db.repos import HoldEntry

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from pathlib import Path

    from ..db.repository import Repository

logger = structlog.get_logger()

HOLDS_FILE = "processing-holds.csv"
_COLUMNS = ("number", "reason", "note")


class HoldFileError(ValueError):
    """清单文件坏了; 消息只含行号与问题类别."""


def read_holds_file(path: Path) -> list[HoldEntry]:
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if missing := [c for c in _COLUMNS if c not in (reader.fieldnames or ())]:
                raise HoldFileError(f"缺列: {', '.join(missing)}")
            entries: list[HoldEntry] = []
            for line, row in enumerate(reader, start=2):
                number = (row.get("number") or "").strip()
                if not match_keys(number):  # 空的或只有横线标点: 认不出任何片, 按坏行算
                    raise HoldFileError(f"第 {line} 行番号为空")
                try:
                    reason = HoldReason((row.get("reason") or "").strip())
                except ValueError:
                    raise HoldFileError(f"第 {line} 行原因不认识") from None
                entries.append(HoldEntry(number, reason, (row.get("note") or "").strip() or None))
    except UnicodeDecodeError:
        raise HoldFileError("编码不是 UTF-8") from None
    except csv.Error:
        raise HoldFileError("不是合法的 CSV") from None
    except OSError as exc:
        raise HoldFileError(f"读不出文件: {type(exc).__name__}") from None
    return entries


def skip_while_holds_broken(
    repo: Repository, hook: Callable[[Sequence[int]], Awaitable[None]]
) -> Callable[[Sequence[int]], Awaitable[None]]:
    """清单文件坏着时, 分组通知不触发自动重跑 / 查重."""

    async def run(group_ids: Sequence[int]) -> None:
        if (await repo.processing_hold_status()).import_error is None:
            await hook(group_ids)

    return run


async def import_holds_file(repo: Repository, data_dir: Path) -> bool:
    """有清单文件就导入. 返回假表示清单有问题 (本次坏了, 或上次坏了还没解决), 调用方不启动自动重跑."""
    path = data_dir / HOLDS_FILE
    if await asyncio.to_thread(path.exists):
        try:
            entries = await asyncio.to_thread(read_holds_file, path)
        except HoldFileError as exc:
            logger.error("processing holds file rejected, nothing imported", error=str(exc))
            await repo.set_processing_hold_import_error(str(exc))
            return False
        added = await repo.add_processing_holds(entries, initialize=True)
        done = path.with_name(f"processing-holds.imported-{datetime.now(UTC):%Y%m%d-%H%M%S}.csv")
        await asyncio.to_thread(path.replace, done)
        unmatched = await repo.unmatched_numbers([e.number for e in entries])
        logger.info("processing holds imported", rows=len(entries), added=added, unmatched=len(unmatched))
    return (await repo.processing_hold_status()).import_error is None
