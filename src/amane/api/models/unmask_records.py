from datetime import datetime

from pydantic import BaseModel, Field, model_validator

from ...aggregate.unmask import UnmaskSpan
from ...aggregate.unmask_tags import TagRestoreItem
from ...enums import MetadataField, UnmaskDecisionAction


class UnmaskDecisionView(BaseModel):
    """一条当前有效的人工判定."""

    start: int
    """打码在原文里的起点; 标签为 -1."""
    masked: str
    """打码字; 标签为类别代码."""
    action: UnmaskDecisionAction
    fill: str | None
    decided_by: str
    note: str | None
    created_at: datetime


class UnmaskRecordItem(BaseModel):
    """一部片一个字段当前的还原记录: 原文、还原后, 每处的判定与依据, 以及这份原文上的人工判定."""

    id: int
    metadata_id: int
    number: str
    title: str | None
    """库里现在的标题 (可能已是译文)."""
    field: MetadataField
    original: str
    """还原前的原文 (标签为换行分隔的原标签)."""
    restored: str
    pending: int
    """待审处数."""
    spans: list[UnmaskSpan] = Field(default_factory=list)
    """标题 / 系列 / 简介: 每处打码的判定与依据."""
    tag_items: list[TagRestoreItem] = Field(default_factory=list)
    """标签: 每个补回 (或人工定为不补) 的类别."""
    decisions: list[UnmaskDecisionView] = Field(default_factory=list)
    """这份原文上当前的人工判定."""
    created_at: datetime


class UnmaskRecordListResponse(BaseModel):
    items: list[UnmaskRecordItem]
    total: int


class UnmaskDecisionRequestItem(BaseModel):
    """对一处打码 (或一个类别) 的判定. ``action`` 为空表示撤销人工判定、回到自动判定."""

    start: int
    masked: str
    action: UnmaskDecisionAction | None
    fill: str | None = None
    note: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _fill_matches_action(self) -> UnmaskDecisionRequestItem:
        if self.action is UnmaskDecisionAction.FILL:
            if not self.fill:
                raise ValueError("选填字时要给出填的字")
        elif self.fill is not None:
            raise ValueError("只有填字时才带 fill")
        return self


class UnmaskResolveRequest(BaseModel):
    decisions: list[UnmaskDecisionRequestItem] = Field(min_length=1, max_length=200)
    rescrape: bool = True
    """写完判定后给这部片排一次刮削 (复用站点快照与译文缓存), 让库值按判定重新生成."""


class UnmaskResolveResponse(BaseModel):
    written: int
    """新写或撤销的判定条数 (与当前判定相同的不算)."""
    rescrape_task_id: int | None
    item: UnmaskRecordItem


class UnmaskTagSourceCount(BaseModel):
    """只有这一个收录站给了、因此补上的类别: 涉及多少部、多少个类别."""

    source: str
    titles: int
    categories: int
    excluded: bool
    """已在设置 ``unmask.tag_exclude_sources`` 里 (重刮后不再补)."""


class UnmaskTagSourcesResponse(BaseModel):
    items: list[UnmaskTagSourceCount]


class UnmaskGroupFilm(BaseModel):
    metadata_id: int
    number: str
    record_id: int


class UnmaskGroup(BaseModel):
    """待审的打码处按「打码字 + 候选写法」归成一组: 同一组里的处候选相同, 一次填同一个字就全部处理."""

    key: str
    """组标识 (打码字 + 候选写法), 提交整组判定时原样带回."""
    masked: str
    options: list[str]
    suggestion: str | None
    """组里最多的一种预选写法."""
    reasons: list[str]
    count: int
    """涉及的处数."""
    films: list[UnmaskGroupFilm]
    """涉及的前几部影片 (界面直接链到详情)."""
    sample_contexts: list[str]


class UnmaskGroupListResponse(BaseModel):
    items: list[UnmaskGroup]
    total: int


class UnmaskGroupResolveRequest(BaseModel):
    key: str
    action: UnmaskDecisionAction
    """``fill`` 填同一个字 / ``keep_masked`` 保留打码."""
    fill: str | None = None
    note: str | None = Field(default=None, max_length=500)
    rescrape: bool = True

    @model_validator(mode="after")
    def _fill_matches_action(self) -> UnmaskGroupResolveRequest:
        if self.action is UnmaskDecisionAction.FILL:
            if not self.fill:
                raise ValueError("选填字时要给出填的字")
        elif self.fill is not None:
            raise ValueError("只有填字时才带 fill")
        return self


class UnmaskGroupResolveResponse(BaseModel):
    records: int
    """处理的记录数."""
    spans: int
    """处理的处数."""
    failed: dict[int, str]
    """没处理成的记录 id -> 原因."""
