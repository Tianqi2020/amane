"""冲突审核「重审」的接口模型."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ...reviews.rejudge.protocol import RejudgeKind


class RejudgeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # (fork) 写错键名回 422, 不按「没给」执行

    dry_run: bool = Field(
        default=True, description="只预估 (默认); 真执行须 dry_run=false 且 confirm=true 并带上预估的 token"
    )
    ids: list[int] | None = Field(default=None, description="只重审这些审核行; 不给为该类全部待审行")
    metadata_ids: list[int] | None = Field(
        default=None,
        description="只重审这些影片的待审行 (影片页 / 落盘前确认选中的影片); 没有影片列的类别 (分类重名等) 不在其内",
    )
    all_samples: bool = Field(default=False, description="预估时每种结果列出全部样例 (默认每种至多 20 条)")
    token: str | None = Field(
        default=None, description="预估返回的摘要; 执行时与现状核对, 不一致返回 409「预估已过期」"
    )
    preview_id: int | None = Field(
        default=None,
        description="预估返回的冻结范围编号 (设置 reviews.rejudge_frozen_scope 开着时优先于 token): 只重审预估判过的行, 预估后变动的行跳过; 编号不存在或已过期返回 409",
    )
    confirm: bool = Field(default=False, description="用户已看过预估并确认执行")
    rescrape_needed: bool = Field(default=False, description="为「需重刮」的片排带缓存的重刮 (缺的站会联网, 不整理)")
    sync_nfo: bool = Field(default=False, description="分类重名自动合并后同步 NFO (会写库目录); 默认不排")


class RejudgeSampleItem(BaseModel):
    id: int
    subject: str
    reason: str
    detail: dict[str, Any] = Field(default_factory=dict)


class RejudgePreviewItem(BaseModel):
    kind: RejudgeKind
    total: int
    counts: dict[str, int]
    """各结果 (auto / withdraw / retag / keep / needs_rescrape / needs_model / skipped) 的行数."""
    samples: dict[str, list[RejudgeSampleItem]]
    """每种结果最多 20 条样例."""
    reasons: dict[str, int] = Field(default_factory=dict)
    """按「结果|理由前缀」归类的计数."""
    rescrape_films: int = 0
    """「需重刮」涉及的影片数."""
    token: str
    preview_id: int | None = Field(
        default=None, description="冻结范围的编号 (设置 reviews.rejudge_frozen_scope 开着时); 执行时带上"
    )


class RejudgeResponse(BaseModel):
    preview: RejudgePreviewItem | None = None
    task_id: int | None = None
    """真执行时建的重审任务."""
    preview_task_id: int | None = None
    """预估超过 ``ASYNC_PREVIEW_SECONDS`` 秒还没算完时, 转成任务接着算: 返回这个任务 (只读, 结果里带 ``preview``), 没有 ``preview``."""


class RejudgeLogItem(BaseModel):
    id: int
    task_id: int | None
    kind: str
    row_table: str
    row_id: int
    outcome: str
    reason: str
    before: dict[str, Any]
    after: dict[str, Any]
    follow_ups: list[dict[str, Any]]
    created_at: datetime
    undone_at: datetime | None
    undo_note: str


class RejudgeLogListResponse(BaseModel):
    items: list[RejudgeLogItem]
    total: int


class RejudgeUndoFailure(BaseModel):
    log_id: int
    reason: str


class RejudgeFilmUndoResponse(BaseModel):
    """按影片整组撤销封面重审的结果."""

    metadata_id: int
    undone: int
    failed: list[RejudgeUndoFailure] = []


class RejudgeBatchUndoResponse(BaseModel):
    """按任务整批撤销的结果: 撤销了几条, 哪几条因审核行之后又被改动等原因没能撤销."""

    task_id: int
    undone: int
    failed: list[RejudgeUndoFailure] = []
