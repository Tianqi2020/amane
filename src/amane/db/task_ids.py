"""(fork) 任务号只增不复用.

清空任务记录后 ``max(id)+1`` 会从头发号, 而审核重审、牌子同步撤回等按任务号找日志的地方、任务日志目录、来源库等还留着旧号,
撤销会把旧记录一起撤掉. 已发出的最大号记在 ``task_id_counter`` 里, 取号与插入在同一事务; 删任务记录不让它变小.
起点由迁移按主库取, 启动时再按别的库、日志目录和数据目录里的记号文件抬高. 记号文件另存已见过的最大号:
主库从备份恢复后计数会倒退, 记号文件与别的库还留着较新的号.
"""

import json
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

from ..sources.safeopen import sqlite_uri
from .models import Task, TaskIdCounter

logger = structlog.get_logger()

_TASK_DIR = re.compile(r"task-(\d+)")
MAX_TASK_ID = 999_999_999
"""认得下的最大任务号. 更大的 (形如时间戳的目录名、别处的脏值) 忽略, 否则起点被永久抬上去."""
_MAIN_DB = "amane.db"
_EPOCH = datetime.min.replace(tzinfo=UTC)
_FLOOR_FILE = "task-id-floor.json"
_TAIL_ROWS = 5000
"""别的库每张表每次启动只看最新写入的这么多行 (按 rowid 倒序)."""
_LOCK_WAIT_S = 1.0
"""别的库被写锁住时最多等这么久: 不为它拖住启动, 下次启动再看."""


async def allocate_task_ids(session: AsyncSession, count: int) -> int:
    """在当前事务里取 ``count`` 个连续任务号, 返回第一个. ``count=0`` 不取号."""
    used = select(func.coalesce(func.max(col(Task.id)), 0)).scalar_subquery()
    stmt = insert(TaskIdCounter).values(id=1, last=used + count)
    stmt = stmt.on_conflict_do_update(
        index_elements=["id"], set_={"last": func.max(col(TaskIdCounter.last), used) + count}
    )
    last = (await session.exec(stmt.returning(col(TaskIdCounter.last)))).scalar_one()
    return last - count + 1


async def raise_task_id_floor(session: AsyncSession, seen: int) -> int:
    """别处见过任务号 ``seen``: 以后发的号都比它大. 返回抬高后的已用最大号."""
    stmt = insert(TaskIdCounter).values(id=1, last=seen)
    stmt = stmt.on_conflict_do_update(index_elements=["id"], set_={"last": func.max(col(TaskIdCounter.last), seen)})
    return (await session.exec(stmt.returning(col(TaskIdCounter.last)))).scalar_one()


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
    except OSError as exc:
        logger.warning("task id scan failed", directory="tasks", error=str(exc))
        return 0
    numbers = (int(m.group(1)) for name in names if (m := _TASK_DIR.fullmatch(name)))
    return max((n for n in numbers if n <= MAX_TASK_ID), default=0)


def read_floor_file(data_dir: Path) -> tuple[int, set[str]]:
    """记号文件里的号与整表扫过的库名; 没有或读不出时是 ``(0, 空)``, 别的库都要整表重扫."""
    try:
        content = json.loads((data_dir / _FLOOR_FILE).read_text(encoding="utf-8"))
        last, scanned = content["last"], {str(name) for name in content["scanned"]}
    except OSError, ValueError, LookupError, TypeError:
        return 0, set()
    if not isinstance(last, int) or last > MAX_TASK_ID:
        return 0, set()
    return last, scanned


def write_floor_file(data_dir: Path, last: int, scanned: set[str]) -> None:
    """原子写记号文件; 写不进只告警."""
    target = data_dir / _FLOOR_FILE
    temporary = target.with_name(f"{_FLOOR_FILE}.tmp")
    try:
        temporary.write_text(json.dumps({"last": last, "scanned": sorted(scanned)}), encoding="utf-8")
        temporary.replace(target)
    except OSError as exc:
        logger.warning("task id floor file not written", error=str(exc))


def _max_in_column(conn: sqlite3.Connection, table: str, column: str, *, tail: bool) -> object:
    sane = f"<= {MAX_TASK_ID}"
    if tail:
        newest = f'SELECT "{column}" AS v FROM "{table}" ORDER BY rowid DESC LIMIT {_TAIL_ROWS}'
        try:
            return conn.execute(f"SELECT max(v) FROM ({newest}) WHERE v {sane}").fetchone()[0]
        except sqlite3.OperationalError as exc:
            if "rowid" not in str(exc):  # WITHOUT ROWID 表没有「最新一段」, 整列取
                raise
    return conn.execute(f'SELECT max("{column}") FROM "{table}" WHERE "{column}" {sane}').fetchone()[0]


def max_task_id_in_side_databases(data_dir: Path, scanned: set[str]) -> tuple[int, set[str]]:
    """数据目录里主库以外各库 (来源库、第二层记录等) 任务号列的最大值, 与整表扫过的库名.

    只读打开. ``scanned`` 里的库每张表只看最新一段; 其余整列取 (部分列没有索引要全表扫), 读成了才记进返回的名单.
    各库互不影响: 一个读不了只它下次重扫.
    """
    highest, done = 0, set(scanned)
    for path in sorted(data_dir.glob("*.db")):
        if path.name == _MAIN_DB:
            continue
        try:
            uri = sqlite_uri(path, "ro")
            with closing(sqlite3.connect(uri, uri=True, timeout=_LOCK_WAIT_S)) as conn:
                tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
                for table in tables:
                    for column in [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]:
                        if "task_id" not in column:
                            continue
                        value = _max_in_column(conn, table, column, tail=path.name in scanned)
                        if isinstance(value, int):
                            highest = max(highest, value)
        except (sqlite3.Error, OSError) as exc:
            logger.warning("task id scan failed", database=path.name, error=str(exc))
        else:
            done.add(path.name)
    return highest, done
