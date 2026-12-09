from datetime import datetime
from enum import StrEnum
from typing import Self

from pydantic import BaseModel, Field, model_validator

from ...db.models import NfoReviewChoice, NfoReviewStatus
from ...enums import MetadataField


class NfoReviewItem(BaseModel):
    id: int
    metadata_id: int
    number: str
    title: str | None
    field: MetadataField
    status: NfoReviewStatus
    choice: NfoReviewChoice | None
    nfo_value: str | int | list[str] | None
    online_value: str | int | list[str] | None
    evidence: dict[str, str | int | list[str]]
    confidence: float | None
    reason: str
    updated_at: datetime


class NfoReviewListResponse(BaseModel):
    items: list[NfoReviewItem]
    total: int


class NfoReviewResolveRequest(BaseModel):
    choice: NfoReviewChoice
    value: str | int | list[str] | None = Field(default=None, description="仅 choice=custom 时给出, 类型须与字段一致")

    @model_validator(mode="after")
    def _value_only_for_custom(self) -> Self:
        if self.choice is NfoReviewChoice.CUSTOM and self.value is None:
            raise ValueError("choice=custom 需要 value")
        if self.choice is not NfoReviewChoice.CUSTOM and self.value is not None:
            raise ValueError("只有 choice=custom 可以给出 value")
        return self


class NfoReviewResolveResponse(BaseModel):
    review: NfoReviewItem
    organize_task_ids: list[int]
    """所在库开启自动整理时, 为该条目的文件入队的整理任务 (重写 NFO)."""


class NfoReadjudicateRequest(BaseModel):
    library_id: int | None = Field(default=None, description="只处理该库; 缺省为全部库")
    dry_run: bool = Field(default=False, description="只统计并列出番号, 不建任务")


class NfoReadjudicateResponse(BaseModel):
    """没有经过大模型 (未启用、请求失败或答复无法解析) 而转了人工的待审条目, 以及重新刮削的提交结果."""

    matched: int
    """涉及的文件数."""
    numbers: list[str]
    """涉及的番号 (去重, 按文件顺序)."""
    submitted: int = 0
    """实际入队的刮削任务数; dry_run 时为 0."""
    overwritten: int = 0
    """其中覆盖了既有排队刮削任务载荷的条数."""
    task_ids: list[int] = Field(default_factory=list)


class NfoRetryItemKind(StrEnum):
    FIELD = "field"
    IDENTITY = "identity"


class NfoRetryRequest(BaseModel):
    field_review_ids: list[int] = Field(
        default_factory=list, max_length=1000, description="要重试的字段冲突判定记录 id"
    )
    identity_review_ids: list[int] = Field(default_factory=list, max_length=1000, description="要重试的身份审核 id")
    all_pending: bool = Field(default=False, description="为真时重试全部待审条目, 忽略上面两个列表")
    kind: NfoRetryItemKind | None = Field(default=None, description="配合 all_pending: 只重试这一类; 缺省为两类都重试")


class NfoRetryOutcome(StrEnum):
    DECIDED = "decided"
    PENDING = "pending"
    RESCRAPE = "rescrape"
    SKIPPED = "skipped"
    FAILED = "failed"


class NfoRetryItem(BaseModel):
    kind: NfoRetryItemKind
    id: int
    outcome: NfoRetryOutcome
    """decided: 采用 (字段) / 判为同一部并清除待审 (身份); pending: 仍待人工; rescrape: 已转重刮; skipped: 已不再待审; failed: 请求失败, 记录没有改动."""


class NfoRetryResponse(BaseModel):
    accepted_fields: int
    accepted_identities: int
    skipped_not_pending: int
    """给出了 id 但已不是待审的条数."""
    skipped_in_flight: int
    """已在重试中, 未重复提交的条数."""
    background: bool
    """为真时在后台执行, 进度见 GET /nfo-reviews/retry/status; 否则 ``items`` 已是结果."""
    items: list[NfoRetryItem]
    rescrape_task_ids: list[int]
    organize_task_ids: list[int]
    """采用了新取值或清除了身份待审后, 为所在库开启自动整理的文件入队的整理任务 (重写 NFO)."""


class NfoRetryStatus(BaseModel):
    running: bool
    total: int
    done: int
    decided: int
    pending: int
    rescrape: int
    skipped: int
    failed: int
    organize_queued: int
    busy_field_review_ids: list[int]
    busy_identity_review_ids: list[int]
