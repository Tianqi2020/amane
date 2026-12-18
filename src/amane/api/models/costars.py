from datetime import datetime
from typing import Literal

from pydantic import BaseModel


class CostarItem(BaseModel):
    """名单不空时漏掉的共演的一条处置记录 (第二层, 见 ``db.models.CostarRecord``)."""

    id: int
    metadata_id: int
    number: str | None = None
    """影片番号 (跨片列表带; 按影片查时为空)."""
    title: str | None = None
    name: str
    status: Literal["adopted", "source_gone", "pending", "revoked", "withdrawn"]  # (fork) withdrawn: 重审撤回
    """``adopted`` 已补进名单 (或用户采纳, 下次重刮补入) / ``pending`` 没补, 等人看 / ``revoked`` 用户撤回, 重刮不再补."""
    reason: (
        Literal[
            "single_source",
            "identity_ambiguous",
            "identity_suspect",
            "identity_confirmed",
            "duplicate_suspect",
            "previously_listed",
            "male_protected",
            "approved",
        ]
        | None
    ) = None
    sources: list[str] = []
    groups: list[str] = []
    written: dict[str, str] = {}
    updated_at: datetime


class CostarListResponse(BaseModel):
    items: list[CostarItem]
    total: int


class CostarDecisionResponse(BaseModel):
    id: int
    status: Literal["adopted", "revoked", "removed"]
    """采纳后 ``adopted``、撤回后 ``revoked``; 撤销撤回删掉记录后 ``removed``."""
