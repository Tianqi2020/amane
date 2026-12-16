"""离线重算 (``RECOMPUTE``) 的接口模型."""

from typing import Any, Literal

from pydantic import BaseModel, Field

from ...handlers import RecomputePayload

__all__ = [
    "RecomputeAdoptRequest",
    "RecomputeAdoptResponse",
    "RecomputeResultDetail",
    "RecomputeResultItem",
    "RecomputeResultsResponse",
    "RecomputeRunItem",
    "RecomputeRunsResponse",
    "RecomputeStartRequest",
    "RecomputeStartResponse",
]


class RecomputeStartRequest(RecomputePayload):
    """发起离线重算 (字段同 ``RecomputePayload``)."""


class RecomputeStartResponse(BaseModel):
    task_id: int


class RecomputeRunItem(BaseModel):
    run_id: str
    scope: str
    params: dict[str, Any] = Field(default_factory=dict)
    state: Literal["running", "done", "interrupted", "failed"] | str
    total: int = 0
    done: int = 0
    counts: dict[str, int] = Field(
        default_factory=dict,
        description="状态计数 (same / differs / needs_model / failed), 差异按 field:<名>, 跳过的写操作按 blocked:<名>",
    )
    last_id: int | None = None
    task_id: int | None = None
    created_at: str
    finished_at: str | None = None


class RecomputeRunsResponse(BaseModel):
    items: list[RecomputeRunItem]


class RecomputeResultItem(BaseModel):
    run_id: str
    metadata_id: int
    number: str
    variant: str = ""
    status: Literal["same", "differs", "needs_model", "failed"]
    changed_fields: list[str] = Field(default_factory=list)
    needs_model: list[str] = Field(default_factory=list, description="闸门记下的需要模型的步骤 (translate:title ...)")
    locked_fields: list[str] = Field(default_factory=list, description="候选与库里不同、但被锁定的字段")
    blocked_side_effects: list[str] = Field(default_factory=list)
    raw_only_sites: list[str] = Field(default_factory=list)
    sources_only_sites: list[str] = Field(default_factory=list)
    error: str | None = None
    created_at: str


class RecomputeResultsResponse(BaseModel):
    items: list[RecomputeResultItem]
    total: int


class RecomputeResultDetail(RecomputeResultItem):
    detail: dict[str, dict[str, Any]] = Field(default_factory=dict, description="字段 -> {stored, candidate}")


class RecomputeAdoptRequest(BaseModel):
    metadata_ids: list[int] = Field(min_length=1, max_length=2000)


class RecomputeAdoptResponse(BaseModel):
    submitted: int
    skipped: list[int] = Field(default_factory=list, description="没有「有差异」的当前结果的影片 id (没排任务)")
    task_ids: list[int] = Field(default_factory=list)
