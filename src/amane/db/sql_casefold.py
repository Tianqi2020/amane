"""(fork) 给 SQLite 注册按 Python ``casefold`` 折大小写的函数.

SQLite 自带的 ``lower()`` 只折 ASCII, 和 Python 侧 ``casefold()`` 过的文字比时, 全角字母等永远对不上.
"""

from typing import Any

from sqlalchemy import String, event, func
from sqlalchemy.engine import Engine
from sqlalchemy.sql.elements import ColumnElement

_FUNC_NAME = "amane_casefold"
_UPPER_NAME = "amane_upper"


@event.listens_for(Engine, "connect")
def _register_sql_function(dbapi_conn: Any, _record: Any) -> None:
    create = getattr(dbapi_conn, "create_function", None)  # 只有 SQLite 的连接有; 其他库 (r18dev 的 PostgreSQL) 跳过
    if create is not None:
        create(_FUNC_NAME, 1, lambda value: value.casefold() if isinstance(value, str) else value, deterministic=True)
        create(_UPPER_NAME, 1, lambda value: value.upper() if isinstance(value, str) else value, deterministic=True)


def folded(column: Any, needle: str) -> ColumnElement[str]:
    """``column`` 折成能和 ``needle`` (已 ``casefold``) 比的写法. ``needle`` 是纯 ASCII 时用内置 ``lower``, 不逐行回调 Python.

    两种写法只在列本身是 ASCII 时等价: ß、ﬁ、开尔文符号这类字符 ``casefold`` 会折成 ASCII, ``lower`` 不会."""
    if needle.isascii():
        return func.lower(column)
    return func.amane_casefold(column, type_=String)


def folded_upper(column: Any, needle: str) -> ColumnElement[str]:
    """``folded`` 的大写版: 和 Python ``upper`` 过的番号比."""
    if needle.isascii():
        return func.upper(column)
    return func.amane_upper(column, type_=String)
