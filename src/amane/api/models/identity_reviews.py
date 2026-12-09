from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel

from ...db.models import IdentityResolution, IdentityReviewKind, IdentityReviewStatus, IdentityVerdict
from ...enums import MetadataField


class IdentityDifference(BaseModel):
    """旧 NFO 与网上不一致的一项 (标题仅供参考)."""

    field: MetadataField
    nfo: str | int | list[str] | None
    online: str | int | list[str] | None


class IdentityReviewItem(BaseModel):
    id: int
    media_file_id: int
    metadata_id: int
    kind: IdentityReviewKind
    """来源: 旧 NFO 身份核对, 或一份副本的片长不符; 同一个文件可以同时有两条."""
    number: str
    title: str | None
    path: str
    status: IdentityReviewStatus
    resolution: IdentityResolution | None
    verdict: IdentityVerdict
    confidence: float | None
    """大模型给出的把握程度; 没有判断时为空."""
    reason: str
    """大模型的理由."""
    file_duration: float | None
    """视频文件的实际时长 (秒)."""
    difference_reasons: list[str]
    differences: list[IdentityDifference]
    updated_at: datetime


class IdentityReviewListResponse(BaseModel):
    items: list[IdentityReviewItem]
    total: int


class IdentityAction(StrEnum):
    SAME = "same"
    """确认视频就是这部片: 清掉待审, 库开了自动整理时提交整理."""


class IdentityResolveRequest(BaseModel):
    action: IdentityAction


class IdentityResolveResponse(BaseModel):
    review: IdentityReviewItem
    organize_task_ids: list[int]
    """库开了自动整理时为该文件入队的整理任务."""
