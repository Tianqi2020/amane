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


class JavlibraryRemoteEntry(SQLModel, table=True):
    """账号三份清单 (已拥有 / 看过了 / 我想要) 的快照: 三份都读完后整体替换; 我们写成功后就地更新这一部."""

    __tablename__ = "javlibrary_remote"  # type: ignore[assignment]

    number: str = Field(primary_key=True)
    """规范化番号 (``number_key``)."""
    video_code: str | None = None
    owned: bool = False
    watched: bool = False
    wanted: bool = False
    first_seen_at: datetime = Field(default_factory=_utcnow)
    last_seen_at: datetime = Field(default_factory=_utcnow)


class JavlibraryRemoteState(SQLModel, table=True):
    """单行: 最近一次完整读完三份清单的时间 (三份都空时快照表没有行, 靠它区分「还没读过」)."""

    __tablename__ = "javlibrary_remote_state"  # type: ignore[assignment]

    id: int = Field(default=1, primary_key=True)
    read_at: datetime = Field(default_factory=_utcnow)


class WatchMark(SQLModel, table=True):
    """看过 (第二层数据): 每个番号一行, 两个来源可同时有. Emby 来源跟着 Emby 现状走, JavLibrary 来源只由用户的决定改."""

    __tablename__ = "watch_marks"  # type: ignore[assignment]

    number: str = Field(primary_key=True)
    from_emby: bool = False
    emby_last_played_at: datetime | None = None
    emby_seen_at: datetime | None = None
    """最后一次在 Emby 里见到这部条目的时间 (条目之后不在了也保留)."""
    javlibrary_at: datetime | None = None
    """用户在差异里选「云端同步到本地」的时间; 空 = 没有 JavLibrary 来源."""


class JavlibraryDecision(SQLModel, table=True):
    """用户对一条差异的决定 (同步 / 忽略); 云端写入的决定排在这里等同步任务执行."""

    __tablename__ = "javlibrary_decisions"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    batch_id: str = Field(index=True)
    number: str = Field(index=True)
    category: str
    action: str
    decided_at: datetime = Field(default_factory=_utcnow)
    status: str = Field(default="pending", index=True)
    """``pending`` 待执行 / ``done`` / ``failed`` / ``skipped`` (忽略, 以后不再列出)."""
    error: str | None = None
    """失败或没写的原因类别."""
    finished_at: datetime | None = None
