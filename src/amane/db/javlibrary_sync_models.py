"""JavLibrary 状态同步的两张表 (fork 自有; 业务见 ``amane.javlibrary_sync``).

- ``javlibrary_sync_entries`` (账本): 每部我们碰过的片一行, 记 JavLibrary 的站内编号 / 写接口 id 与我们最后写入的状态.
  **不对 ``metadata`` 建外键**: 影片从片库删掉后账本行要留着, 「账本里有、片库里没有」正是删除判定.
- ``javlibrary_wanted`` (想要清单): 账号上点了「我想要」的片 (只读存下, 供找资源用); 以账号现状为准, 不再想要的行随同步删除.
  同样不挂外键 (想要的片通常不在片库).
"""

from datetime import UTC, datetime

import sqlalchemy as sa
from sqlmodel import Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(UTC)


class JavlibrarySyncEntry(SQLModel, table=True):
    __tablename__ = "javlibrary_sync_entries"  # type: ignore[assignment]

    number: str = Field(primary_key=True)
    """规范化番号 (``javlibrary_sync.codes.number_key``: 去空白、大写)."""
    video_code: str | None = None
    """JavLibrary 站内编号 (详情页 ``/cn/?v=<编号>``)."""
    ajax_id: str | None = None
    """写接口用的影片 id (详情页脚本的 ``$ajaxid``)."""
    page_number: str | None = None
    """取到 ``ajax_id`` 的那个详情页上显示的番号; 用前要与账本的番号核对 (``is_same_number``), 对不上就丢弃重取."""
    owned: bool | None = None
    """我们最后写入的「已拥有」状态; ``None`` = 没写过."""
    watched: bool | None = None
    """我们最后写入的「看过了」状态; ``None`` = 没写过."""
    synced_at: datetime | None = None
    """最后一次成功写入的时间."""
    owned_pending: bool | None = None
    """准备写、还不知道写没写成的「已拥有」值 (写请求发出前记下, 有结果即清); 下次同步按账号现状核实."""
    watched_pending: bool | None = None
    """同上, 「看过了」."""
    last_error: str | None = None
    """最后一次失败的类别名 (``javlibrary_sync.errors``; 不含站点应答原文); 成功后清空."""
    delete_confirmed: bool = Field(default=False, sa_column_kwargs={"server_default": sa.false()})
    """用户已确认过「这一批删掉的片可以撤标记」 (删除刹车放行; 见 ``javlibrary_sync.executor``)."""
    updated_at: datetime = Field(default_factory=_utcnow)


class JavlibraryWantedEntry(SQLModel, table=True):
    __tablename__ = "javlibrary_wanted"  # type: ignore[assignment]

    number: str = Field(primary_key=True)
    video_code: str
    first_seen_at: datetime = Field(default_factory=_utcnow)
    """首次在想要清单里看到的时间 (近似「加入时间」: 站点只给最后更新时间, 不给加入时间)."""
    last_seen_at: datetime = Field(default_factory=_utcnow)
