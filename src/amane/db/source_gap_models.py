"""(fork) 「暂时找不到 (无源)」的派生表 (业务见 ``amane.handlers.source_gaps``).

每部片每个资料项一行, 只放问过的来源都没给能用的东西的项. 除再试记账外每一列都能从影片当前字段、``raw``、来源库 (``sources.db``)
与现行设置重算; 证据本身仍在第一层, 这里只是给列表筛选、统计与自动再试用的索引.
"""

from datetime import datetime

from sqlalchemy import Column
from sqlmodel import JSON, Field, SQLModel


class SourceGap(SQLModel, table=True):
    __tablename__ = "source_gaps"  # type: ignore[assignment]

    metadata_id: int = Field(primary_key=True, foreign_key="metadata.id", ondelete="CASCADE")
    item: str = Field(primary_key=True)
    """``CompletenessItem`` 的值."""
    state: str
    """``nosource`` 问过的都没有 / ``partial`` 问过的都没有, 但还有站没问过且不会自动去问 / ``waiting`` 正在重新问
    (暂时失败或还没问完) / ``found`` 后来找到了 (留 90 天备查)."""
    kind: str | None = None
    """``no_url`` 没有地址 / ``dead_urls`` 有地址都不能用."""
    considered: list[list[str]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    """已经处理过的候选来源 ``[键, 版本]``: 站名, 或 ``res:<资源兜底>``; 多出来或版本变了的才算「来源有变化」."""
    classified_at: datetime
    """这一段「找不到」开始的时间 (按时间再试从它或上次再试算起)."""
    auto_retries: int = 0
    """按时间再试过几次 (来源变化与手动的不计)."""
    failed_retries: int = 0
    """这一段「暂时失败」按退避再试过几次; 重新得到明确答复 (回到「找不到」) 时归零."""
    last_retry_at: datetime | None = None
    last_retry_cause: str | None = None
    """``new_source`` / ``rule_change`` / ``timer`` / ``manual``; ``manual_requested`` = 点了「全部再试」还没排上."""
    resolved_at: datetime | None = None
    resolved_by: str | None = None
