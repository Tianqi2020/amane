"""论坛下载的三张表 (fork 自有; 业务见 ``amane.forum``).

- ``forum_resources``: 搜到的帖子, 按帖子 id 去重 (每个候选帖只下载一次).
- ``forum_links``: 从下载物里抽出的链接 (``(resource_id, source, value)`` 唯一).
- ``forum_tracking``: 要找的番号与排期 (「想要」清单同步来的 + 手动添加的).

三张表都不挂外键: 想要的片通常不在片库, 帖子被站方删掉后已抽出的链接仍要留着.
"""

from datetime import UTC, date, datetime

import sqlalchemy as sa
from sqlmodel import Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(UTC)


class ForumResource(SQLModel, table=True):
    __tablename__ = "forum_resources"  # type: ignore[assignment]

    resource_id: str = Field(primary_key=True)
    """帖子 id (站方给的字符串, ``/resources/<id>``)."""
    number: str = Field(index=True)
    """规范化番号 (``javlibrary_sync.codes.number_key``)."""
    board_id: str | None = None
    board_name: str | None = None
    title: str = ""
    found_at: datetime = Field(default_factory=_utcnow)
    downloaded_at: datetime | None = None
    download_file: str | None = None
    """下载到的附件, 相对 ``data_dir`` 的路径."""
    last_error: str | None = None
    """最后一次失败的类别名 (不含页面文本); 成功后清空."""


class ForumLink(SQLModel, table=True):
    __tablename__ = "forum_links"  # type: ignore[assignment]
    __table_args__ = (
        sa.UniqueConstraint("resource_id", "source", "value", name="uq_forum_links_resource_source_value"),
    )

    id: int | None = Field(default=None, primary_key=True)
    number: str = Field(index=True)
    resource_id: str = Field(index=True)
    source: str
    """``amane.enums.ForumSource`` 的取值."""
    value: str
    """链接; ``baidu_qr`` 时是二维码图片相对 ``data_dir`` 的路径."""
    extract_code: str | None = None
    unzip_password: str | None = None
    decode_status: str | None = None
    """``baidu_qr`` 的二维码解码结果: ``ok`` / ``failed`` (读不出二维码或图片坏) / ``rejected`` (不是百度网盘链接); 空 = 还没解过. 解过一次不再解."""
    decoded_url: str | None = None
    """``decode_status = ok`` 时二维码里的分享链接 (``pan.baidu.com`` / ``yun.baidu.com``); 只当文本存, 不请求."""
    decoded_code: str | None = None
    """二维码链接里 ``?pwd=`` 带的提取码."""
    created_at: datetime = Field(default_factory=_utcnow)


class ForumTracking(SQLModel, table=True):
    __tablename__ = "forum_tracking"  # type: ignore[assignment]

    number: str = Field(primary_key=True)
    origin: str
    """``wanted`` (JavLibrary 想要清单同步来的) / ``manual`` (用户手动添加)."""
    release_date: date | None = None
    added_at: datetime = Field(default_factory=_utcnow)
    next_search_at: datetime | None = None
    """下次搜索时间; ``None`` = 不再搜索 (找到了或已过截止)."""
    last_searched_at: datetime | None = None
    stop_after: datetime | None = None
    found: bool = Field(default=False, sa_column_kwargs={"server_default": sa.false()})
    last_result: str | None = None
    """最近一次搜索的结果类别 (``found`` / ``no_candidates`` / ``quota_skipped`` / ``failed`` ...)."""
