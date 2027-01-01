"""(fork) 库由外部程序导入时用到的几项只读操作: 读导入记录、查库在不在、核对读得了上一版, 和给人看的说明.

全部用只读账号 (``R18Config.read_url``). 报错文字只带库名、账号名和异常类型, 不带连接串、密码、主机.
"""

from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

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
            row = (await conn.execute(text(f"SELECT * FROM {META_TABLE} LIMIT 1"))).mappings().first()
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


def unreadable_message(config: R18Config, database: str, exc: BaseException) -> str:
    user = config.read_user
    return (
        f"只读账号读不了 {database}（{error_name(exc)}）。要在导入端补授权："
        f'GRANT CONNECT ON DATABASE "{database}" TO {user}; 并在该库里 GRANT USAGE ON SCHEMA public TO {user}; '
        f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {user};"
    )


def rollback_hint(config: R18Config, etag: str | None, meta: Mapping[str, Any], *, lead: bool = True) -> str:
    """在导入端怎么退回; ``lead`` 为假时省掉开头的「在导入端」."""
    skip = f"ETag {etag}" if etag else f"文件 {meta.get('filename') or '?'}"
    where = "在导入端" if lead else ""
    return f"{where}把 {config.db_name}_prev 换回 {config.db_name}，并让导入端跳过 {skip} 这一份"
