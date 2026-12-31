from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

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


class UnmaskGroupFilmState(StrEnum):
    """(fork) 组里一部片的打码处现在是怎么定的."""

    PENDING = "pending"
    """待审."""
    LLM = "llm"
    """大模型按全库同一打码定的 (或旧的逐部大模型答案)."""
    WORD_MANUAL = "word_manual"
    """按「这一组全部」的人工判定定的."""
    FILM_MANUAL = "film_manual"
    """这部片单独定的 (只改这一处 / 勾选的几部): 「这一组全部」不改它."""


class UnmaskSpanRef(BaseModel):
    """(fork) 打码处的标识: 哪条还原记录的哪个起点."""

    record_id: int
    start: int


class UnmaskGroupFilm(BaseModel):
    metadata_id: int
    number: str
    record_id: int
    state: UnmaskGroupFilmState = UnmaskGroupFilmState.PENDING
    fill: str | None = None
    """现在填的字 (保留打码 / 待审时为空)."""
    title: str | None = None
    count: int = 1
    """这部片里这样定的处数."""
    spans: list[UnmaskSpanRef] = Field(default_factory=list)
    """(fork) 这样定的每一处, 整组判定时带回."""
    scores: list[dict[str, float | None]] = Field(default_factory=list)
    """(fork) 模型打过分的每一处各一项: 候选 → 分 (没打分的为空)."""
    score_models: list[str] = Field(default_factory=list)
    """(fork) 与 ``scores`` 一一对应: 打分的型号; 记录里没记的为空字符串."""


class UnmaskWordDecisionView(BaseModel):
    """(fork) 一组的全库人工判定."""

    action: UnmaskDecisionAction
    word: str | None


class UnmaskGroup(BaseModel):
    """打码处归成的一组. 几个整词都能填的处按「候选整词」归组 (全库同一打码, 可整组定、可只定勾选的几部);
    其余待审的处按「打码字 + 候选写法」归组."""

    key: str
    """组标识, 提交判定时原样带回."""
    masked: str
    options: list[str]
    words: list[str] = Field(default_factory=list)
    """(fork) 与 ``options`` 一一对应的整词; 按打码字归的组为空."""
    suggestion: str | None
    """组里最多的一种预选写法."""
    reasons: list[str]
    count: int
    """涉及的处数."""
    pending: int = 0
    """(fork) 其中待审的处数."""
    word_decision: UnmaskWordDecisionView | None = None
    """(fork) 当前的全库人工判定."""
    films: list[UnmaskGroupFilm]
    """涉及的影片 (界面直接链到详情、可勾选): 每部按「怎么定的 + 填的字」各一条, 处数合起来等于组的 ``count``."""
    sample_contexts: list[str]


class UnmaskGroupListResponse(BaseModel):
    items: list[UnmaskGroup]
    total: int


class UnmaskGroupResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # (fork) 写错键名回 422, 不按「没给」执行

    key: str
    action: UnmaskDecisionAction | None
    """``fill`` 填同一个字 / ``keep_masked`` 保留打码 / 空 = 撤销 (回到自动判定)."""
    fill: str | None = None
    """组的候选写法之一 (``options`` 里的)."""
    scope: Literal["all", "films", "state"] = "all"
    """(fork) ``all``: 这一组全部 (按整词归的组写全库判定, 以后新进的片也照它; 单独定过的片不改);
    ``films``: 只改 ``metadata_ids`` 里的几部 (写这几部的单部判定, 优先于全库判定);
    ``state``: 只改现在是 ``state`` 这样定的处 (写单部判定), 同一部片里别的处不动."""
    state: UnmaskGroupFilmState | None = None
    metadata_ids: list[int] = Field(default_factory=list, max_length=500)
    spans: list[UnmaskSpanRef] = Field(default_factory=list)
    """(fork) 用户看到的那几处 (``films[].spans``): 只处理这些, 之后新进的不动. 整词组的 ``all`` 写的是全库判定
    (本来就管以后新进的), 不用给; 别的情况必填."""
    note: str | None = Field(default=None, max_length=500)
    rescrape: bool = True

    @model_validator(mode="after")
    def _fill_matches_action(self) -> UnmaskGroupResolveRequest:
        if self.action is UnmaskDecisionAction.FILL:
            if not self.fill:
                raise ValueError("选填字时要给出填的字")
        elif self.fill is not None:
            raise ValueError("只有填字时才带 fill")
        if self.scope == "films" and not self.metadata_ids:
            raise ValueError("只改勾选的几部时要给出影片")
        if (self.scope == "state") != (self.state is not None):
            raise ValueError("只改某一块时要给出是哪一块, 别的范围不带")
        if self.scope == "state" and self.action is None and self.state is not UnmaskGroupFilmState.FILM_MANUAL:
            raise ValueError("这一块没有单独判定可以撤销")
        return self


class UnmaskGroupResolveResponse(BaseModel):
    records: int
    """处理的记录数."""
    spans: int
    """处理的处数."""
    failed: dict[int, str]
    """没处理成的记录 id -> 原因."""
    skipped: int = 0
    """(fork) 请求里点名但没处理的处数: 已被重刮换掉, 或已经不是原来那一块."""
