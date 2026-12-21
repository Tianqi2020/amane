"""「加入下载」请求表 (fork 自有; 业务见 ``amane.downloads``).

一部片一行 (主键是规范化番号), 记用户把它放进下载列表的请求与 JavLibrary「我想要」的写入进度.
**不挂外键**: 想要下载的片通常不在片库, 片库删片后请求行也要能留着对账.

请求本身只有三个状态 (``status``): ``active`` 进行中 / ``canceled`` 用户取消 / ``done`` 片库里出现了这部片的视频.
界面上的「待下载 / 有链接 / 没找到」由追踪项与链接数实时算, 不存 (见 ``downloads.states``).
"""

from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlmodel import JSON, Column, Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(UTC)


class DownloadRequest(SQLModel, table=True):
    __tablename__ = "download_requests"  # type: ignore[assignment]
    __table_args__ = (sa.Index("ix_download_requests_jl", "jl_state", "jl_next_at"),)

    number: str = Field(primary_key=True)
    """规范化番号 (``javlibrary_sync.codes.number_key``)."""
    kind: str = "download"
    """``download`` (没有这部片的视频) / ``redownload`` (弃置过, 重新下载)."""
    status: str = Field(default="active", index=True)
    """``active`` / ``canceled`` / ``done``."""
    search_mode: str = "listed"
    """``listed`` 只在下载列表里, 还没排搜索 / ``scheduled`` 已交给论坛追踪 (马上开始或定时任务)."""
    metadata_id: int | None = None
    source: str = "series"
    """从哪里加的: ``series`` / ``alerts`` / ``meta`` / ``list``."""
    prev_origin: str | None = None
    """交给论坛追踪前, 这个番号已有的追踪项来源 (``wanted`` / ``manual``); 取消 / 完成时据此还原. 之前没有追踪项为空."""
    jl_state: str = "none"
    """JavLibrary「我想要」的写入状态: ``none`` 不写 / ``pending_add`` / ``writing`` / ``added`` 我们写入的 / ``preexisting`` 本来就想要 /
    ``pending_remove`` / ``removed`` / ``not_on_site`` 站上没有 / ``failed`` 连续失败."""
    jl_intent: str | None = None
    """写入意图 (``writing`` 时记着是加还是撤, 进程中断后据此恢复): ``add`` 加 (还没发出) / ``add_sent`` 加 (写请求已发出或正在发) / ``remove`` 撤;
    ``add_resume`` 是中断后恢复出来的待加: 重写时页面已是想要, 算我们写的 (取消下载时要撤). 其余状态为空."""
    jl_video_code: str | None = None
    jl_error: str | None = None
    """最近一次失败的类别名 (不含页面原文)."""
    jl_attempts: int = 0
    jl_next_at: datetime | None = None
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)
    canceled_at: datetime | None = None
    done_at: datetime | None = None
    discard_archives: list[dict[str, Any]] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    """重新下载到手后「只清除弃置标记」时, 旧弃置记录里的压缩包指向 (``DiscardedArchive`` 的 JSON): 清状态会清掉弃置记录, 压缩包不能因此没人指向 (压缩包本身不碰)."""
