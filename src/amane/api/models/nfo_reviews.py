from datetime import datetime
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
