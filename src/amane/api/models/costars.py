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
            "no_longer_conflict",
            "superseded",
            "unrevoked",
            "identity_ambiguous",
            "identity_suspect",
            "identity_confirmed",
            "profile_backed",
            "single_source_no_conflict",
            "title_named",
            "wiki_listed",
            "era_mismatch",
            "duplicate_suspect",
            "previously_listed",
            "male_protected",
            "reference_only",
            "ts_signal",
            "short_name",
            "same_seat",
            "count_mismatch",
            "official_count_matched",
            "possible_rename",
            "official_complete",
            "mirror_only",
            "same_person",
            "replaced_by_full_name",
            "unverified_credit",
            "actor_pages",
            "page_unverified",
            "page_counter",
            "page_unmatched",
            "page_unmatched_listed",
            "other_film",
            "list_backed",
            "mirror_unchecked",
            "before_debut",
            "approved",
        ]
        | None
    ) = None
    sources: list[str] = []
    groups: list[str] = []
    written: dict[str, str] = {}
    basis: str | None = None
    """(fork) 判定依据的文字说明."""
    updated_at: datetime


class CostarListResponse(BaseModel):
    items: list[CostarItem]
    total: int


class CostarDecisionResponse(BaseModel):
    id: int
    status: Literal["adopted", "revoked", "removed"]
    """采纳后 ``adopted``、撤回后 ``revoked``; 撤销撤回删掉记录后 ``removed``."""


class CostarGroupFilm(BaseModel):
    metadata_id: int
    number: str | None
    record_id: int


class CostarGroup(BaseModel):
    """待审共演按演员归组: 同一个名字出现在几部片里, 一次采纳 / 驳回处理整组."""

    name: str
    count: int
    reasons: list[str]
    groups: list[str]
    """给出他的站点组 (各片合起来)."""
    films: list[CostarGroupFilm]
    """涉及的全部影片 (界面链到详情)."""


class CostarGroupListResponse(BaseModel):
    items: list[CostarGroup]
    total: int


class CostarGroupDecisionRequest(BaseModel):
    name: str
    action: Literal["adopt", "revoke"]


class CostarGroupDecisionResponse(BaseModel):
    action: Literal["adopt", "revoke"]
    records: int
    """处理的记录数."""
