"""(fork) 库由外部程序导入时用到的几项只读操作: 读导入记录、查库在不在、核对读得了上一版, 和给人看的说明.

全部用只读账号 (``R18Config.read_url``). 报错文字只带库名、账号名和异常类型, 不带连接串、密码、主机.
"""

from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from .database import is_connection_error
from .importer import META_TABLE

if TYPE_CHECKING:
    from ...config import R18Config

#: 表不存在 / 库不存在: 就是「没有导入记录」. 别的错误 (连不上、没权限) 是「没读到」.
_ABSENT_CODES = frozenset({"42P01", "3D000"})


def _chain(exc: BaseException) -> list[BaseException]:
    """SQLAlchemy 包着的拆 ``.orig`` 与 ``__cause__``; 由外到内."""
    out: list[BaseException] = []
    pending: list[object] = [exc]
    while pending:
        error = pending.pop(0)
        if isinstance(error, BaseException) and error not in out:
            out.append(error)
            pending += [getattr(error, "orig", None), error.__cause__]
    return out


def _sqlstates(exc: BaseException) -> list[str]:
    return [code for error in _chain(exc) if isinstance(code := getattr(error, "sqlstate", None), str)]


def error_name(exc: BaseException) -> str:
    """最里层的异常类型名."""
    return type(_chain(exc)[-1]).__name__


@asynccontextmanager
async def _connect(config: R18Config, database: str) -> AsyncGenerator[AsyncConnection]:
    engine = create_async_engine(
        config.read_url(database=database), hide_parameters=True, connect_args={"timeout": config.connect_timeout}
    )
    try:
        async with engine.connect() as conn:
            yield conn
    finally:
        await engine.dispose()


async def read_record(config: R18Config, database: str) -> dict[str, Any] | None:
    """``database`` 里的导入记录; 没有记录表 (或库不在) 为 ``None``, 读不了照抛."""
    try:
        async with _connect(config, database) as conn:
            row = (await conn.execute(text(f"SELECT * FROM public.{META_TABLE} LIMIT 1"))).mappings().first()
    except Exception as exc:
        if any(getattr(error, "sqlstate", None) in _ABSENT_CODES for error in _chain(exc)):
            return None
        raise
    return dict(row) if isinstance(row, Mapping) else None


async def database_exists(config: R18Config, name: str) -> bool:
    """经正式库的只读连接查 ``pg_database``."""
    async with _connect(config, config.db_name) as conn:
        query = text("SELECT 1 FROM pg_database WHERE datname = :d")
        return (await conn.execute(query, {"d": name})).scalar() is not None


async def check_readable(config: R18Config, database: str) -> None:
    """只读账号读得了 ``database`` 的导入记录和影片表; 读不了照抛."""
    await read_record(config, database)
    async with _connect(config, database) as conn:
        await conn.execute(text("SELECT 1 FROM derived_video LIMIT 1"))


Step = Literal["record", "exists", "previous"]
"""读到哪一步: 正式库的导入记录 / 经正式库查有没有上一版 / 读上一版."""


def _grants(config: R18Config, database: str) -> str:
    user = config.read_user
    return (
        f"要在导入端补授权："
        f'GRANT CONNECT ON DATABASE "{database}" TO {user}; 并在该库里 GRANT USAGE ON SCHEMA public TO {user}; '
        f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {user};"
    )


def failure_message(config: R18Config, step: Step, exc: BaseException) -> str:
    """按原因说清读不到的是哪个库. 连接类的文字带「连不上」: 任务系统认它作网络错误, 会自动再试; 其余不带."""
    live = step != "previous"
    database = config.db_name if live else f"{config.db_name}_prev"
    label = f"正式库 {database}" if live else f" {database}"
    name = error_name(exc)
    codes = _sqlstates(exc)
    if any(code.startswith("28") for code in codes):
        return f"只读账号登录不了{label}（{name}），核对设置里的只读账号和密码"
    if is_connection_error(exc):
        return f"连不上{label}（{name}），这次没核对"
    denied = "42501" in codes
    if step == "previous" and (denied or "42P01" in codes):  # 缺 USAGE 时 PostgreSQL 报表不存在
        return f"只读账号读不了 {database}（{name}）。{_grants(config, database)}"
    if step == "record":
        message = f"读不到{label} 的导入记录（{name}），没法判断是不是外部导入"
    elif step == "exists":
        message = f"查不了{label} 里有没有上一版（{name}），这次没核对"
    else:
        message = f"读不了 {database}（{name}），这次没核对"
    return f"{message}。{_grants(config, database)}" if denied else message


def disconnected_message(exc: BaseException) -> str:
    """比对中途出错而库没换: 连接断了的带「连不上」(会自动再试)."""
    if is_connection_error(exc):
        return f"比对中途连接断开（{error_name(exc)}），这次没核对（连不上数据库）"
    return f"比对中途出错（{error_name(exc)}），这次没核对"


def rollback_hint(config: R18Config, etag: str | None, meta: Mapping[str, Any], *, lead: bool = True) -> str:
    """在导入端怎么退回; ``lead`` 为假时省掉开头的「在导入端」."""
    skip = f"ETag {etag}" if etag else f"文件 {meta.get('filename') or '?'}"
    where = "在导入端" if lead else ""
    return f"{where}把 {config.db_name}_prev 换回 {config.db_name}，并让导入端跳过 {skip} 这一份"
