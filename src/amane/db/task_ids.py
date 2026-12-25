"""(fork) 任务号只增不复用.

清空任务记录后 ``max(id)+1`` 会从头发号, 而审核重审、牌子同步撤回等按任务号找日志的地方、任务日志目录、来源库等还留着旧号,
撤销会把旧记录一起撤掉. 已发出的最大号记在 ``task_id_counter`` 里, 取号与插入在同一事务; 删任务记录不让它变小.
起点由迁移按主库取, 启动时再按别的库与日志目录里见过的号抬高 (``seen_task_id``).
"""

import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import structlog
from sqlalchemy import DateTime, func, literal, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Mapped
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col
from sqlmodel.ext.asyncio.session import AsyncSession

from .models import Task, TaskIdCounter

logger = structlog.get_logger()

_TASK_DIR = re.compile(r"task-(\d+)")
_MAIN_DB = "amane.db"
_EPOCH = datetime.min.replace(tzinfo=UTC)


async def allocate_task_ids(session: AsyncSession, count: int) -> int:
    """在当前事务里取 ``count`` 个连续任务号, 返回第一个. ``count=0`` 不取号."""
    used = select(func.coalesce(func.max(col(Task.id)), 0)).scalar_subquery()
    stmt = insert(TaskIdCounter).values(id=1, last=used + count, side_scanned=False)
    stmt = stmt.on_conflict_do_update(
        index_elements=["id"], set_={"last": func.max(col(TaskIdCounter.last), used) + count}
    )
    last = (await session.exec(stmt.returning(col(TaskIdCounter.last)))).scalar_one()
    return last - count + 1


async def raise_task_id_floor(session: AsyncSession, seen: int, *, side_scanned: bool) -> None:
    """别处见过任务号 ``seen``: 以后发的号都比它大. ``side_scanned`` 记下别的库扫过了."""
    stmt = insert(TaskIdCounter).values(id=1, last=seen, side_scanned=side_scanned)
    set_: dict = {"last": func.max(col(TaskIdCounter.last), seen)}
    if side_scanned:
        set_["side_scanned"] = True
    await session.exec(stmt.on_conflict_do_update(index_elements=["id"], set_=set_))


def since_task(moment: Mapped[datetime], task_id: int | None) -> ColumnElement[bool]:
    """按任务号找记录时再加的一道: 记录时间不早于该任务的创建时间 (早于它的是同号旧任务留下的). 任务行已删时不限制."""
    created = select(col(Task.created_at)).where(col(Task.id) == task_id).scalar_subquery()
    return moment >= func.coalesce(created, literal(_EPOCH, DateTime()))


def max_task_id_in_logs(log_dir: Path) -> int:
    """任务日志目录 (``tasks/task-{id}``) 里见过的最大号."""
    try:
        names = [path.name for path in (log_dir / "tasks").iterdir()]
    except FileNotFoundError:
        return 0
    return max((int(m.group(1)) for name in names if (m := _TASK_DIR.fullmatch(name))), default=0)


def max_task_id_in_side_databases(data_dir: Path) -> tuple[int, bool]:
    """数据目录里主库以外各库 (来源库、第二层记录等) 任务号列的最大值, 与是否每个库都读到了. 只读打开, 部分列没有索引要全表扫."""
    highest, complete = 0, True
    for path in sorted(data_dir.glob("*.db")):
        if path.name == _MAIN_DB:
            continue
        try:
            with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)) as conn:
                tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
                for table in tables:
                    for column in [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]:
                        if "task_id" not in column:
                            continue
                        (value,) = conn.execute(f'SELECT max("{column}") FROM "{table}"').fetchone()
                        if isinstance(value, int):
                            highest = max(highest, value)
        except sqlite3.Error as exc:
            complete = False
            logger.warning("task id scan failed", database=path.name, error=str(exc))
    return highest, complete
